// 模拟盘守护进程的启动器：由 launchd 运行，安装见 scripts/daemon_service.sh install。
//
// 为什么不让 launchd 直接跑 bash：项目在 ~/Documents（文稿）里，macOS 只允许用户点过"允许"的程序
// 访问文稿，launchd 直接启动的 /bin/bash 会被拒绝（Operation not permitted）。
// 这个启动器打包成 ~/Applications/WebullPaperDaemon.app，第一次运行时 macOS 弹窗问一次；
// 它启动的 bash / python 子进程沿用这个授权。
//
// 它只做一件事：运行 `bash daemon_service.sh run`，把停止信号转给子进程，子进程退出后它也退出
// （launchd 随后按 KeepAlive 重新拉起）。脚本路径在编译时写死，不接受别的命令。
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <sys/wait.h>

#ifndef SERVICE_SCRIPT
#error "compile with -DSERVICE_SCRIPT='\"/path/to/daemon_service.sh\"'"
#endif

extern char **environ;
static volatile pid_t child = 0;

static void forward(int sig) {
    if (child > 0) kill(child, sig);
}

int main(void) {
    struct sigaction sa = {0};
    sa.sa_handler = forward;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    char *argv[] = {"/bin/bash", SERVICE_SCRIPT, "run", NULL};
    pid_t pid;
    int rc = posix_spawn(&pid, "/bin/bash", NULL, NULL, argv, environ);
    if (rc != 0) {
        fprintf(stderr, "launcher: posix_spawn failed: %d\n", rc);
        return 1;
    }
    child = pid;

    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("launcher: waitpid");
            return 1;
        }
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
