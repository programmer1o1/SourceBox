// SourceBox server plugin
//
// A tiny Source engine server plugin (loaded by the engine from addons/sourcebox_plugin.vdf) that lets the
// SourceBox Python bridge run console commands in single-player games that have
// no VScript: Half-Life 2, Episodes 1/2, Lost Coast, Portal.
//
// It deliberately does NOT use the Source SDK headers. Every interface it needs
// is declared by hand below, so it builds with a plain i686 mingw-w64 compiler.
// The layouts were checked against ValveSoftware/source-sdk-2013:
//   public/engine/iserverplugin.h  (ISERVERPLUGINCALLBACKS001/002/003)
//   public/eiface.h                (IVEngineServer::ServerCommand is vtable slot 36)
//
// Protocol: newline-terminated text over TCP 127.0.0.1:<port>.
//   first line  : AUTH <token>        (token is read from sourcebox_plugin.key)
//   later lines : a console command   -> replies "OK" once queued
// Anything that does not authenticate is dropped, so a web page poking at the
// port cannot run console commands. Each connection has its own thread (up to 16).
//
// Commands are queued by the socket thread and handed to the engine from
// GameFrame, because the engine is not thread safe.

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <windows.h>
#include <ws2tcpip.h>

#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <string>
#include <vector>

#define SB_METHOD __attribute__((thiscall))
#define SB_VERSION "1.0.0"
#define SB_DEFAULT_PORT 28455

typedef void *(*CreateInterfaceFn)(const char *name, int *returnCode);
struct edict_t;
struct CCommand;
typedef int PLUGIN_RESULT;      // PLUGIN_CONTINUE == 0
typedef int QueryCvarCookie_t;
typedef int EQueryCvarValueStatus;

// ---------------------------------------------------------------------------
// engine side

static void *g_engine = nullptr;  // IVEngineServer*

typedef void(__attribute__((thiscall)) * ServerCommandFn)(void *self, const char *cmd);
typedef void(__attribute__((thiscall)) * ServerExecuteFn)(void *self);
static const int kServerCommandSlot = 36;
static const int kServerExecuteSlot = 37;

static void *engine_slot(int slot) {
    void **vtable = *reinterpret_cast<void ***>(g_engine);
    return vtable[slot];
}

// The engine's ServerCommand rejects text that does not end in '\n' or ';'
// ("Error, bad server command"), so make sure it does.
static void engine_command(const char *line) {
    if (!g_engine) return;
    std::string text(line);
    if (text.empty() || (text.back() != ';' && text.back() != '\n')) text += ';';
    reinterpret_cast<ServerCommandFn>(engine_slot(kServerCommandSlot))(g_engine, text.c_str());
}

static void engine_execute() {
    if (!g_engine) return;
    reinterpret_cast<ServerExecuteFn>(engine_slot(kServerExecuteSlot))(g_engine);
}

// ---------------------------------------------------------------------------
// socket thread

static const int kMaxClients = 16;  // authenticated or not; the rest are refused

static CRITICAL_SECTION g_lock;
static std::vector<SOCKET> g_clients;  // live connections, guarded by g_lock
static volatile LONG g_active = 0;     // client threads still running
static std::deque<std::string> g_queue;
static volatile LONG g_running = 0;
static HANDLE g_thread = nullptr;
static SOCKET g_listen = INVALID_SOCKET;
static std::string g_token;
static int g_port = SB_DEFAULT_PORT;

static std::string module_directory() {
    HMODULE self = nullptr;
    GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                           GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                       reinterpret_cast<LPCSTR>(&module_directory), &self);
    char path[MAX_PATH] = {0};
    GetModuleFileNameA(self, path, MAX_PATH);
    std::string dir(path);
    size_t slash = dir.find_last_of("\\/");
    return slash == std::string::npos ? std::string() : dir.substr(0, slash + 1);
}

// Appends to sourcebox_plugin.log beside the DLL, so a failed load can be diagnosed
// without a debugger. The bridge tracks the file and removes it on exit.
static void sb_log(const char *format, ...) {
    static std::string path;
    if (path.empty()) path = module_directory() + "sourcebox_plugin.log";
    FILE *f = fopen(path.c_str(), "ab");
    if (!f) return;
    SYSTEMTIME t;
    GetLocalTime(&t);
    fprintf(f, "%02d:%02d:%02d.%03d ", t.wHour, t.wMinute, t.wSecond, t.wMilliseconds);
    va_list args;
    va_start(args, format);
    vfprintf(f, format, args);
    va_end(args);
    fputc('\n', f);
    fclose(f);
}

// sourcebox_plugin.key: line 1 = token, optional line 2 = port
static bool load_key() {
    std::string path = module_directory() + "sourcebox_plugin.key";
    FILE *f = fopen(path.c_str(), "rb");
    if (!f) return false;
    char buf[256] = {0};
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = 0;
    std::string text(buf);
    size_t eol = text.find_first_of("\r\n");
    g_token = text.substr(0, eol);
    if (eol != std::string::npos) {
        size_t next = text.find_first_not_of("\r\n", eol);
        if (next != std::string::npos) {
            int port = atoi(text.c_str() + next);
            if (port > 1023 && port < 65536) g_port = port;
        }
    }
    return g_token.size() >= 16;  // refuse to run with a missing or trivial token
}

static bool send_all(SOCKET s, const char *text) {
    return send(s, text, static_cast<int>(strlen(text)), 0) != SOCKET_ERROR;
}

static void serve_client(SOCKET client) {
    // Poll with a short receive timeout so the thread notices Unload promptly: the
    // plugin must not have threads running inside it when the game frees the DLL.
    // An unauthenticated peer gets kAuthSeconds, then is dropped.
    const DWORD kPollMs = 200;
    const ULONGLONG kAuthSeconds = 5;
    setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char *>(&kPollMs),
               sizeof(kPollMs));
    const ULONGLONG deadline = GetTickCount64() + kAuthSeconds * 1000;
    std::string pending;
    bool authed = false;
    char chunk[512];
    while (g_running) {
        int got = recv(client, chunk, sizeof(chunk), 0);
        if (got == 0) break;  // peer closed
        if (got < 0) {
            int error = WSAGetLastError();
            if (error != WSAETIMEDOUT && error != WSAEWOULDBLOCK) break;
            if (!authed && GetTickCount64() > deadline) break;  // never authenticated
            continue;
        }
        pending.append(chunk, got);
        if (pending.size() > 4096) break;  // not a line-oriented peer
        size_t eol;
        while ((eol = pending.find('\n')) != std::string::npos) {
            std::string line = pending.substr(0, eol);
            pending.erase(0, eol + 1);
            while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();
            if (!authed) {
                if (line != "AUTH " + g_token) {
                    sb_log("rejected an unauthenticated connection");
                    send_all(client, "DENIED\n");
                    closesocket(client);
                    return;
                }
                authed = true;
                sb_log("client authenticated");
                send_all(client, "READY " SB_VERSION "\n");
                continue;
            }
            if (line.empty() || line.size() > 400) {
                send_all(client, "ERR\n");
                continue;
            }
            EnterCriticalSection(&g_lock);
            if (g_queue.size() < 256) g_queue.push_back(line);
            LeaveCriticalSection(&g_lock);
            send_all(client, "OK\n");
        }
    }
    closesocket(client);
}

static void forget_client(SOCKET client) {
    EnterCriticalSection(&g_lock);
    for (size_t i = 0; i < g_clients.size(); i++) {
        if (g_clients[i] == client) {
            g_clients.erase(g_clients.begin() + i);
            break;
        }
    }
    LeaveCriticalSection(&g_lock);
}

// One thread per connection, so a slow or silent peer never blocks the others.
static DWORD WINAPI client_thread(LPVOID arg) {
    SOCKET client = static_cast<SOCKET>(reinterpret_cast<UINT_PTR>(arg));
    serve_client(client);  // closes the socket when it returns
    forget_client(client);
    InterlockedDecrement(&g_active);
    return 0;
}

static DWORD WINAPI listen_thread(LPVOID) {
    while (g_running) {
        SOCKET client = accept(g_listen, nullptr, nullptr);
        if (client == INVALID_SOCKET) break;  // listener closed by Unload

        if (g_active >= kMaxClients) {
            sb_log("refused a connection: %d clients already connected", kMaxClients);
            closesocket(client);
            continue;
        }
        EnterCriticalSection(&g_lock);
        g_clients.push_back(client);
        LeaveCriticalSection(&g_lock);
        InterlockedIncrement(&g_active);
        HANDLE thread = CreateThread(nullptr, 0, client_thread,
                                     reinterpret_cast<LPVOID>(static_cast<UINT_PTR>(client)), 0,
                                     nullptr);
        if (!thread) {
            InterlockedDecrement(&g_active);
            forget_client(client);
            closesocket(client);
            continue;
        }
        CloseHandle(thread);  // never joined: g_active tracks it instead
    }
    return 0;
}

static bool start_server() {
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return false;
    g_listen = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (g_listen == INVALID_SOCKET) return false;
    sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(static_cast<u_short>(g_port));
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);  // never listen beyond this machine
    if (bind(g_listen, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) == SOCKET_ERROR ||
        listen(g_listen, 32) == SOCKET_ERROR) {
        closesocket(g_listen);
        g_listen = INVALID_SOCKET;
        return false;
    }
    InterlockedExchange(&g_running, 1);
    g_thread = CreateThread(nullptr, 0, listen_thread, nullptr, 0, nullptr);
    return g_thread != nullptr;
}

static void stop_server() {
    InterlockedExchange(&g_running, 0);
    if (g_listen != INVALID_SOCKET) {
        closesocket(g_listen);
        g_listen = INVALID_SOCKET;
    }
    if (g_thread) {
        WaitForSingleObject(g_thread, 2000);
        CloseHandle(g_thread);
        g_thread = nullptr;
    }
    // Wake every client thread (shutdown only; each thread closes its own socket),
    // then wait for them: none may still be running when the DLL is unloaded.
    EnterCriticalSection(&g_lock);
    for (SOCKET client : g_clients) shutdown(client, SD_BOTH);
    LeaveCriticalSection(&g_lock);
    for (int i = 0; i < 100 && g_active > 0; i++) Sleep(20);
    if (g_active > 0) sb_log("Unload: %ld client thread(s) did not stop in time", g_active);
    WSACleanup();
}

static void drain_queue() {
    static bool first = true;
    if (first) {
        first = false;
        sb_log("first GameFrame");
    }
    for (;;) {
        std::string line;
        EnterCriticalSection(&g_lock);
        if (!g_queue.empty()) {
            line = g_queue.front();
            g_queue.pop_front();
        }
        LeaveCriticalSection(&g_lock);
        if (line.empty()) return;
        sb_log("running: %s", line.c_str());
        engine_command(line.c_str());
        engine_execute();
    }
}

BOOL WINAPI DllMain(HINSTANCE, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) sb_log("DLL attached (pid %lu)", GetCurrentProcessId());
    if (reason == DLL_PROCESS_DETACH) sb_log("DLL detached");
    return TRUE;
}

// ---------------------------------------------------------------------------
// plugin callbacks. The three interface versions share one body; they differ
// only in what comes after NetworkIDValidated, and in ClientCommand's argument
// list. thiscall is callee-cleaned, so a wrong argument count would corrupt the
// stack, which is why 001/002 and 003 are separate classes.

static bool plugin_load(CreateInterfaceFn engineFactory) {
    InitializeCriticalSection(&g_lock);
    static const char *const kEngineVersions[] = {"VEngineServer023", "VEngineServer022",
                                                  "VEngineServer021"};
    sb_log("Load called");
    for (const char *name : kEngineVersions) {
        g_engine = engineFactory(name, nullptr);
        sb_log("engine factory %s -> %p", name, g_engine);
        if (g_engine) break;
    }
    if (!g_engine) {
        sb_log("Load FAILED: engine offers none of VEngineServer021/022/023");
        return false;  // older engine: slot 36 is not guaranteed, so do not guess
    }
    if (!load_key()) {
        sb_log("Load FAILED: sourcebox_plugin.key missing or token too short");
        return false;
    }
    if (!start_server()) {
        sb_log("Load FAILED: could not listen on 127.0.0.1:%d (WSA error %d)", g_port,
               WSAGetLastError());
        return false;
    }
    sb_log("Load OK: listening on 127.0.0.1:%d", g_port);
    return true;
}

static void plugin_unload() {
    sb_log("Unload called");
    stop_server();
    g_engine = nullptr;
    DeleteCriticalSection(&g_lock);
}

#define SB_COMMON_CALLBACKS                                                                  \
    virtual bool SB_METHOD Load(CreateInterfaceFn f, CreateInterfaceFn) { return plugin_load(f); } \
    virtual void SB_METHOD Unload() { plugin_unload(); }                                      \
    virtual void SB_METHOD Pause() {}                                                        \
    virtual void SB_METHOD UnPause() {}                                                      \
    virtual const char *SB_METHOD GetPluginDescription() { return "SourceBox " SB_VERSION; } \
    virtual void SB_METHOD LevelInit(char const *) {}                                        \
    virtual void SB_METHOD ServerActivate(edict_t *, int, int) {}                            \
    virtual void SB_METHOD GameFrame(bool) { drain_queue(); }                                \
    virtual void SB_METHOD LevelShutdown() {}                                                \
    virtual void SB_METHOD ClientActive(edict_t *) {}                                        \
    virtual void SB_METHOD ClientDisconnect(edict_t *) {}                                    \
    virtual void SB_METHOD ClientPutInServer(edict_t *, char const *) {}                     \
    virtual void SB_METHOD SetCommandClient(int) {}                                          \
    virtual void SB_METHOD ClientSettingsChanged(edict_t *) {}                               \
    virtual PLUGIN_RESULT SB_METHOD ClientConnect(bool *, edict_t *, const char *,           \
                                                  const char *, char *, int) { return 0; }

// 001 (Episode 1): ClientCommand(edict_t*), ends at NetworkIDValidated
class PluginV1 {
public:
    SB_COMMON_CALLBACKS
    virtual PLUGIN_RESULT SB_METHOD ClientCommand(edict_t *) { return 0; }
    virtual PLUGIN_RESULT SB_METHOD NetworkIDValidated(const char *, const char *) { return 0; }
};

// 002 (Orange Box): adds OnQueryCvarValueFinished
class PluginV2 {
public:
    SB_COMMON_CALLBACKS
    virtual PLUGIN_RESULT SB_METHOD ClientCommand(edict_t *) { return 0; }
    virtual PLUGIN_RESULT SB_METHOD NetworkIDValidated(const char *, const char *) { return 0; }
    virtual void SB_METHOD OnQueryCvarValueFinished(QueryCvarCookie_t, edict_t *,
                                                    EQueryCvarValueStatus, const char *,
                                                    const char *) {}
};

// 003 (SDK 2013): ClientCommand takes a CCommand, adds edict alloc/free
class PluginV3 {
public:
    SB_COMMON_CALLBACKS
    virtual PLUGIN_RESULT SB_METHOD ClientCommand(edict_t *, const CCommand &) { return 0; }
    virtual PLUGIN_RESULT SB_METHOD NetworkIDValidated(const char *, const char *) { return 0; }
    virtual void SB_METHOD OnQueryCvarValueFinished(QueryCvarCookie_t, edict_t *,
                                                    EQueryCvarValueStatus, const char *,
                                                    const char *) {}
    virtual void SB_METHOD OnEdictAllocated(edict_t *) {}
    virtual void SB_METHOD OnEdictFreed(const edict_t *) {}
};

static PluginV1 g_pluginV1;
static PluginV2 g_pluginV2;
static PluginV3 g_pluginV3;

extern "C" __declspec(dllexport) void *CreateInterface(const char *name, int *returnCode) {
    void *found = nullptr;
    if (name && strcmp(name, "ISERVERPLUGINCALLBACKS003") == 0) found = &g_pluginV3;
    else if (name && strcmp(name, "ISERVERPLUGINCALLBACKS002") == 0) found = &g_pluginV2;
    else if (name && strcmp(name, "ISERVERPLUGINCALLBACKS001") == 0) found = &g_pluginV1;
    sb_log("CreateInterface(%s) -> %s", name ? name : "(null)", found ? "found" : "not offered");
    if (returnCode) *returnCode = found ? 0 : 1;
    return found;
}
