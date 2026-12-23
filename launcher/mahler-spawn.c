/* Named, grantable launcher for one long-lived Mahler service (mahler#2317):
 * `mahler-<service> -- <command> [args...]`.
 *
 * macOS checks privacy permissions against a process's "responsible" process.
 * The launcher first makes itself that process (re-spawning in place, same pid,
 * with responsibility disclaimed), then runs the command as a child (not exec)
 * and stays alive until it exits, forwarding stop signals. The service name is
 * fixed at compile time (-DSERVICE_ID), so each service gets its own binary and
 * grants. Built and ad-hoc signed by launcher/install.sh. */
#include <errno.h>
#include <mach-o/dyld.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/param.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef SERVICE_ID
#error "build with -DSERVICE_ID=\"name\""
#endif
#define NAME "mahler-" SERVICE_ID
/* Holds our own pid across the in-place re-spawn, so it cannot loop and a
 * nested launcher does not mistake an inherited value for its own. */
#define MARKER "MAHLER_SPAWN_DISCLAIMED"

/* Private libSystem call (also used by LLDB and Chromium). */
extern int responsibility_spawnattrs_setdisclaim(posix_spawnattr_t *, int);

extern char **environ;
static volatile pid_t child = 0;

static void forward(int sig) {
    pid_t pid = child;
    if (pid > 0)
        kill(pid, sig);
}

/* Returns only if it could not (or need not) re-spawn. */
static void disclaim(char **argv) {
    char self[32];
    snprintf(self, sizeof self, "%d", (int)getpid());
    const char *done = getenv(MARKER);
    /* Do not ask responsibility_get_pid_responsible_for_pid: once the inherited
     * responsible process has exited it answers with our own pid, yet our
     * children would not be charged to us. Always re-spawn once. */
    if (done != NULL && strcmp(done, self) == 0)
        return;
    char path[MAXPATHLEN];
    uint32_t size = sizeof path;
    posix_spawnattr_t attr;
    int rc = _NSGetExecutablePath(path, &size) != 0 ? ENAMETOOLONG : posix_spawnattr_init(&attr);
    if (rc == 0)
        rc = responsibility_spawnattrs_setdisclaim(&attr, 1);
    if (rc == 0)
        rc = posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETEXEC);
    if (rc == 0 && setenv(MARKER, self, 1) != 0)
        rc = errno;
    if (rc == 0)
        rc = posix_spawn(NULL, path, NULL, &attr, argv, environ);
    /* Run the service anyway: a missing grant is better than no service. */
    fprintf(stderr, NAME ": could not take responsibility: %s\n", strerror(rc));
}

int main(int argc, char **argv) {
    if (argc < 3 || strcmp(argv[1], "--") != 0) {
        fprintf(stderr, "usage: " NAME " -- command [args...]\n");
        return 2;
    }
    disclaim(argv);
    unsetenv(MARKER);

    /* Hold stop signals until there is a child to forward them to. */
    sigset_t stops, original;
    sigemptyset(&stops);
    sigaddset(&stops, SIGTERM);
    sigaddset(&stops, SIGINT);
    sigaddset(&stops, SIGHUP);
    sigprocmask(SIG_BLOCK, &stops, &original);

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = forward;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    posix_spawnattr_t attr;
    pid_t pid;
    int rc = posix_spawnattr_init(&attr);
    if (rc == 0)
        rc = posix_spawnattr_setsigmask(&attr, &original);
    if (rc == 0)
        rc = posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK);
    if (rc == 0)
        rc = posix_spawnp(&pid, argv[2], NULL, &attr, argv + 2, environ);
    if (rc != 0) {
        fprintf(stderr, NAME ": spawn %s failed: %s\n", argv[2], strerror(rc));
        return 127;
    }
    child = pid;
    sigprocmask(SIG_SETMASK, &original, NULL);

    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror(NAME ": waitpid");
            return 127;
        }
    }
    if (WIFEXITED(status))
        return WEXITSTATUS(status);
    if (WIFSIGNALED(status))
        return 128 + WTERMSIG(status);
    return 127;
}
