#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#ifdef GUI
#define INTERPRETER L"pythonw.exe"
#else
#define INTERPRETER L"python.exe"
#endif

#define MAX_COMMAND 32768

static wchar_t launcher[MAX_COMMAND];
static wchar_t interpreter[MAX_COMMAND];
static wchar_t command[MAX_COMMAND];
static STARTUPINFOW startup;
static PROCESS_INFORMATION process;

__declspec(noreturn) static void fail(void)
{
    static const char message[] = "Evok could not start the virtual environment interpreter.\r\n";
    DWORD written;
    WriteFile(GetStdHandle(STD_ERROR_HANDLE), message, sizeof(message) - 1, &written, NULL);
    ExitProcess(1);
}

static wchar_t *append(wchar_t *cursor, const wchar_t *text)
{
    while (*text != L'\0') {
        if (cursor == command + MAX_COMMAND - 1) {
            fail();
        }
        *cursor++ = *text++;
    }
    return cursor;
}

#ifdef MANAGED
/* Managed launchers carry an absolute Python path and its byte length in
 * the ZIP comment. The ZIP payload is the wrapper's Python entry point. */
static void read_interpreter(void)
{
    HANDLE file = CreateFileW(launcher, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                              FILE_ATTRIBUTE_NORMAL, NULL);
    LARGE_INTEGER offset;
    DWORD size, read;
    offset.QuadPart = -(LONGLONG)sizeof(size);
    if (file == INVALID_HANDLE_VALUE ||
        !SetFilePointerEx(file, offset, NULL, FILE_END) ||
        !ReadFile(file, &size, sizeof(size), &read, NULL) || read != sizeof(size) ||
        size < sizeof(wchar_t) || size > sizeof(interpreter) || size % sizeof(wchar_t)) {
        fail();
    }
    offset.QuadPart -= size;
    if (!SetFilePointerEx(file, offset, NULL, FILE_END) ||
        !ReadFile(file, interpreter, size, &read, NULL) || read != size ||
        interpreter[size / sizeof(wchar_t) - 1] != L'\0') {
        fail();
    }
    CloseHandle(file);
}
#endif

void launch(void)
{
    DWORD length = GetModuleFileNameW(NULL, launcher, MAX_COMMAND);
    if (!length || length >= MAX_COMMAND) {
        fail();
    }
#ifdef MANAGED
    read_interpreter();
#else
    DWORD directory = length;
    while (directory && launcher[directory - 1] != L'\\') {
        --directory;
    }
    if (!directory || directory + sizeof(INTERPRETER) / sizeof(wchar_t) > MAX_COMMAND) {
        fail();
    }
    for (DWORD i = 0; i < directory; ++i) {
        interpreter[i] = launcher[i];
    }
    for (DWORD i = 0; INTERPRETER[i]; ++i) {
        interpreter[directory + i] = INTERPRETER[i];
    }
#endif

    /* Preserve everything after argv[0] for Python's Windows argument parser. */
    const wchar_t *tail = GetCommandLineW();
    BOOL quoted = FALSE;
    while (*tail && (quoted || (*tail != L' ' && *tail != L'\t'))) {
        if (*tail == L'"') {
            quoted = !quoted;
        }
        ++tail;
    }
    wchar_t *cursor = append(command, L"\"");
    cursor = append(cursor, interpreter);
#ifdef MANAGED
    cursor = append(cursor, L"\" -I \"");
#else
    cursor = append(cursor, L"\" \"");
#endif
    cursor = append(cursor, launcher);
    cursor = append(cursor, L"\"");
    *append(cursor, tail) = L'\0';

    startup.cb = sizeof(startup);
    if (!CreateProcessW(interpreter, command, NULL, NULL, TRUE, 0, NULL, NULL, &startup, &process)) {
        fail();
    }
    CloseHandle(process.hThread);
    DWORD status = 1;
    WaitForSingleObject(process.hProcess, INFINITE);
    GetExitCodeProcess(process.hProcess, &status);
    CloseHandle(process.hProcess);
    ExitProcess(status);
}
