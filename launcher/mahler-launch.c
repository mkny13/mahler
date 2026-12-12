/* Named, FDA-grantable entrypoint for launchd's local.mahler job.
 * Runs exactly `/bin/sh $HOME/.mahler/bin/mahler-launcher` as a child (not
 * exec) so this binary stays the responsible process for macOS privacy
 * checks. Install-time only: built and ad-hoc signed by launcher/install.sh. */
#include <errno.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile pid_t child = 0;

static void forward(int sig) {
    pid_t pid = child;
    if (pid > 0)
        kill(pid, sig);
}

int main(int argc, char **argv) {
    (void)argv;
    if (argc != 1) {
        fprintf(stderr, "usage: mahler-launch (takes no arguments)\n");
        return 2;
    }
    const char *home = getenv("HOME");
    if (home == NULL || home[0] == '\0') {
        fprintf(stderr, "mahler-launch: HOME is not set\n");
        return 127;
    }
    char path[PATH_MAX];
    int n = snprintf(path, sizeof path, "%s/.mahler/bin/mahler-launcher", home);
    if (n < 0 || (size_t)n >= sizeof path) {
        fprintf(stderr, "mahler-launch: HOME path too long\n");
        return 127;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = forward;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    char *args[] = {"/bin/sh", path, NULL};
    pid_t pid;
    int rc = posix_spawn(&pid, "/bin/sh", NULL, NULL, args, environ);
    if (rc != 0) {
        fprintf(stderr, "mahler-launch: spawn /bin/sh failed: %s\n", strerror(rc));
        return 127;
    }
    child = pid;

    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("mahler-launch: waitpid");
            return 127;
        }
    }
    if (WIFEXITED(status))
        return WEXITSTATUS(status);
    if (WIFSIGNALED(status))
        return 128 + WTERMSIG(status);
    return 127;
}
