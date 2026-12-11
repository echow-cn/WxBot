// LD_PRELOAD stub: 仅对微信主进程延迟加载 frida-gadget，避免子进程继承导致冲突/卡死
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <dlfcn.h>
#include <pthread.h>

#define GADGET_PATH "/config/woc-hook/libfrida-gadget.so"

static int is_wechat_main(void)
{
    char buf[8192];
    int fd = open("/proc/self/cmdline", O_RDONLY);
    if (fd < 0) return 0;
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return 0;
    buf[n] = '\0';

    // 主进程 argv[0] 指向 wechat 本体，且通常只有 1 个参数
    if (!strstr(buf, "/opt/wechat/wechat")) return 0;
    if (strstr(buf, "--type=")) return 0;

    int argc = 0;
    for (ssize_t i = 0; i < n; i++) {
        if (buf[i] == '\0') {
            argc++;
            if (i == n - 1) break;
        }
    }
    return argc <= 1;
}

static void *loader_thread(void *arg)
{
    (void)arg;
    sleep(3);                       // 等微信完成早期初始化，避免 loader 阶段死锁
    void *h = dlopen(GADGET_PATH, RTLD_NOW | RTLD_GLOBAL);
    if (!h) {
        FILE *f = fopen("/config/woc-hook/stub.log", "a");
        if (f) { fprintf(f, "dlopen failed: %s\n", dlerror()); fclose(f); }
    } else {
        FILE *f = fopen("/config/woc-hook/stub.log", "a");
        if (f) { fprintf(f, "gadget loaded ok\n"); fclose(f); }
    }
    return NULL;
}

__attribute__((constructor)) static void stub_init(void)
{
    unsetenv("LD_PRELOAD");         // 阻止子进程继承注入
    if (!is_wechat_main()) return;

    pthread_t t;
    pthread_attr_t a;
    pthread_attr_init(&a);
    pthread_attr_setdetachstate(&a, PTHREAD_CREATE_DETACHED);
    if (pthread_create(&t, &a, loader_thread, NULL) != 0) {
        // 极端情况下退化为主线程同步加载
        dlopen(GADGET_PATH, RTLD_NOW | RTLD_GLOBAL);
    }
    pthread_attr_destroy(&a);
}
