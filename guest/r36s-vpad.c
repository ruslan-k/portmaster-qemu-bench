// guest/r36s-vpad.c — Universal Virtual Gamepad + Absolute Mouse uinput daemon for PortMaster QEMU Bench
// Static ARM64 build: gcc -O2 -static -Wall -o r36s-vpad.aarch64 guest/r36s-vpad.c
//
// Configurable via environment variables (defaults match R36S):
//   VPAD_NAME    (default: "GO-Super Gamepad")
//   VPAD_VENDOR  (default: "0x484b")
//   VPAD_PRODUCT (default: "0x1100")
//   VPAD_WIDTH   (default: "640")
//   VPAD_HEIGHT  (default: "480")
//
// Control FIFO: /run/r36s-vpad.fifo
// Commands:
//   tap BTN [ms] | down BTN | up BTN | chord B1 B2 [ms]
//   stick L|R x y [ms] | dpad x y [ms]
//   mouse_move x y | mouse_click x y | mouse_rclick [x y] | mouse_wheel delta
//   reset
#include <fcntl.h>
#include <linux/uinput.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int g_width = 640;
static int g_height = 480;

static const int ALL_BTNS[] = {
    BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST, BTN_TL, BTN_TR,
    BTN_TL2, BTN_TR2, BTN_SELECT, BTN_START, BTN_THUMBL, BTN_THUMBR,
    BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT
};

static void emit(int fd, int type, int code, int val) {
    struct input_event ie = { .type = type, .code = code, .value = val };
    if (write(fd, &ie, sizeof(ie)) < 0) {}
}

static void sync_ev(int fd) { emit(fd, EV_SYN, SYN_REPORT, 0); }

static int map_btn(const char *name) {
    if (!strcmp(name, "A")) return BTN_EAST;
    if (!strcmp(name, "B")) return BTN_SOUTH;
    if (!strcmp(name, "X")) return BTN_NORTH;
    if (!strcmp(name, "Y")) return BTN_WEST;
    if (!strcmp(name, "L1")) return BTN_TL;
    if (!strcmp(name, "R1")) return BTN_TR;
    if (!strcmp(name, "L2")) return BTN_TL2;
    if (!strcmp(name, "R2")) return BTN_TR2;
    if (!strcmp(name, "L3")) return BTN_THUMBL;
    if (!strcmp(name, "R3")) return BTN_THUMBR;
    if (!strcmp(name, "SELECT")) return BTN_SELECT;
    if (!strcmp(name, "START")) return BTN_START;
    if (!strcmp(name, "UP")) return BTN_DPAD_UP;
    if (!strcmp(name, "DOWN")) return BTN_DPAD_DOWN;
    if (!strcmp(name, "LEFT")) return BTN_DPAD_LEFT;
    if (!strcmp(name, "RIGHT")) return BTN_DPAD_RIGHT;
    return -1;
}

static int clamp(int v, int lo, int hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static void setup_abs(int fd, int code, int min, int max) {
    struct uinput_abs_setup abs = { .code = code };
    abs.absinfo.minimum = min;
    abs.absinfo.maximum = max;
    ioctl(fd, UI_SET_ABSBIT, code);
    ioctl(fd, UI_ABS_SETUP, &abs);
}

static unsigned short parse_hex_env(const char *key, unsigned short fallback) {
    const char *v = getenv(key);
    if (!v || !*v) return fallback;
    return (unsigned short)strtoul(v, NULL, 0);
}

static int parse_int_env(const char *key, int fallback) {
    const char *v = getenv(key);
    if (!v || !*v) return fallback;
    int val = atoi(v);
    return val > 0 ? val : fallback;
}

static int create_gamepad(void) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (fd < 0) return -1;

    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    for (size_t i = 0; i < sizeof(ALL_BTNS) / sizeof(ALL_BTNS[0]); i++)
        ioctl(fd, UI_SET_KEYBIT, ALL_BTNS[i]);

    ioctl(fd, UI_SET_EVBIT, EV_ABS);
    setup_abs(fd, ABS_X, -32768, 32767);
    setup_abs(fd, ABS_Y, -32768, 32767);
    setup_abs(fd, ABS_RX, -32768, 32767);
    setup_abs(fd, ABS_RY, -32768, 32767);
    setup_abs(fd, ABS_HAT0X, -1, 1);
    setup_abs(fd, ABS_HAT0Y, -1, 1);

    const char *name = getenv("VPAD_NAME");
    if (!name || !*name) name = "GO-Super Gamepad";

    struct uinput_setup usetup = {0};
    snprintf(usetup.name, UINPUT_MAX_NAME_SIZE, "%s", name);
    usetup.id.bustype = BUS_HOST;
    usetup.id.vendor  = parse_hex_env("VPAD_VENDOR", 0x484b);
    usetup.id.product = parse_hex_env("VPAD_PRODUCT", 0x1100);
    usetup.id.version = 0x0100;
    ioctl(fd, UI_DEV_SETUP, &usetup);
    ioctl(fd, UI_DEV_CREATE);
    return fd;
}

static int create_mouse(void) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (fd < 0) return -1;

    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    ioctl(fd, UI_SET_KEYBIT, BTN_LEFT);
    ioctl(fd, UI_SET_KEYBIT, BTN_RIGHT);
    ioctl(fd, UI_SET_KEYBIT, BTN_MIDDLE);

    ioctl(fd, UI_SET_EVBIT, EV_ABS);
    setup_abs(fd, ABS_X, 0, g_width);
    setup_abs(fd, ABS_Y, 0, g_height);

    ioctl(fd, UI_SET_EVBIT, EV_REL);
    ioctl(fd, UI_SET_RELBIT, REL_WHEEL);

    struct uinput_setup usetup = {0};
    snprintf(usetup.name, UINPUT_MAX_NAME_SIZE, "PortMaster Virtual Mouse");
    usetup.id.bustype = BUS_USB;
    usetup.id.vendor  = parse_hex_env("VPAD_VENDOR", 0x484b);
    usetup.id.product = (unsigned short)(parse_hex_env("VPAD_PRODUCT", 0x1100) + 1);
    usetup.id.version = 0x0100;
    ioctl(fd, UI_DEV_SETUP, &usetup);
    ioctl(fd, UI_DEV_CREATE);
    return fd;
}

static void reset_all(int gfd, int mfd) {
    for (size_t i = 0; i < sizeof(ALL_BTNS) / sizeof(ALL_BTNS[0]); i++)
        emit(gfd, EV_KEY, ALL_BTNS[i], 0);
    emit(gfd, EV_ABS, ABS_X, 0);
    emit(gfd, EV_ABS, ABS_Y, 0);
    emit(gfd, EV_ABS, ABS_RX, 0);
    emit(gfd, EV_ABS, ABS_RY, 0);
    emit(gfd, EV_ABS, ABS_HAT0X, 0);
    emit(gfd, EV_ABS, ABS_HAT0Y, 0);
    sync_ev(gfd);
    if (mfd >= 0) {
        emit(mfd, EV_KEY, BTN_LEFT, 0);
        emit(mfd, EV_KEY, BTN_RIGHT, 0);
        emit(mfd, EV_KEY, BTN_MIDDLE, 0);
        sync_ev(mfd);
    }
}

int main(void) {
    g_width = parse_int_env("VPAD_WIDTH", 640);
    g_height = parse_int_env("VPAD_HEIGHT", 480);

    int gfd = create_gamepad();
    if (gfd < 0) return 1;
    int mfd = create_mouse();

    unlink("/run/r36s-vpad.fifo");
    mkfifo("/run/r36s-vpad.fifo", 0666);
    chmod("/run/r36s-vpad.fifo", 0666);
    int fifo = open("/run/r36s-vpad.fifo", O_RDWR);
    FILE *fp = fdopen(fifo, "r");

    char line[128], b1[16], b2[16], side[8];
    while (fgets(line, sizeof(line), fp)) {
        int ms = 120, x = 0, y = 0, hold_ms = 0, delta = 0;
        if (!strncmp(line, "reset", 5)) {
            reset_all(gfd, mfd);
        } else if (sscanf(line, "tap %15s %d", b1, &ms) >= 1) {
            int c = map_btn(b1);
            if (c >= 0) {
                emit(gfd, EV_KEY, c, 1); sync_ev(gfd);
                usleep(ms * 1000);
                emit(gfd, EV_KEY, c, 0); sync_ev(gfd);
            }
        } else if (sscanf(line, "down %15s", b1) == 1) {
            int c = map_btn(b1);
            if (c >= 0) { emit(gfd, EV_KEY, c, 1); sync_ev(gfd); }
        } else if (sscanf(line, "up %15s", b1) == 1) {
            int c = map_btn(b1);
            if (c >= 0) { emit(gfd, EV_KEY, c, 0); sync_ev(gfd); }
        } else if (sscanf(line, "chord %15s %15s %d", b1, b2, &ms) >= 2) {
            int c1 = map_btn(b1), c2 = map_btn(b2);
            if (c1 >= 0 && c2 >= 0) {
                emit(gfd, EV_KEY, c1, 1); emit(gfd, EV_KEY, c2, 1); sync_ev(gfd);
                usleep(ms * 1000);
                emit(gfd, EV_KEY, c1, 0); emit(gfd, EV_KEY, c2, 0); sync_ev(gfd);
            }
        } else if (sscanf(line, "stick %7s %d %d %d", side, &x, &y, &hold_ms) >= 3) {
            int ax = (side[0] == 'R') ? ABS_RX : ABS_X;
            int ay = (side[0] == 'R') ? ABS_RY : ABS_Y;
            emit(gfd, EV_ABS, ax, clamp(x, -32768, 32767));
            emit(gfd, EV_ABS, ay, clamp(y, -32768, 32767));
            sync_ev(gfd);
            if (hold_ms > 0) {
                usleep(hold_ms * 1000);
                emit(gfd, EV_ABS, ax, 0); emit(gfd, EV_ABS, ay, 0); sync_ev(gfd);
            }
        } else if (sscanf(line, "dpad %d %d %d", &x, &y, &hold_ms) >= 2) {
            emit(gfd, EV_ABS, ABS_HAT0X, clamp(x, -1, 1));
            emit(gfd, EV_ABS, ABS_HAT0Y, clamp(y, -1, 1));
            sync_ev(gfd);
            if (hold_ms > 0) {
                usleep(hold_ms * 1000);
                emit(gfd, EV_ABS, ABS_HAT0X, 0); emit(gfd, EV_ABS, ABS_HAT0Y, 0); sync_ev(gfd);
            }
        } else if (mfd >= 0 && sscanf(line, "mouse_move %d %d", &x, &y) == 2) {
            emit(mfd, EV_ABS, ABS_X, clamp(x, 0, g_width));
            emit(mfd, EV_ABS, ABS_Y, clamp(y, 0, g_height));
            sync_ev(mfd);
        } else if (mfd >= 0 && sscanf(line, "mouse_click %d %d", &x, &y) == 2) {
            emit(mfd, EV_ABS, ABS_X, clamp(x, 0, g_width));
            emit(mfd, EV_ABS, ABS_Y, clamp(y, 0, g_height));
            sync_ev(mfd);
            usleep(40000);
            emit(mfd, EV_KEY, BTN_LEFT, 1); sync_ev(mfd);
            usleep(70000);
            emit(mfd, EV_KEY, BTN_LEFT, 0); sync_ev(mfd);
        } else if (mfd >= 0 && !strncmp(line, "mouse_rclick", 12)) {
            if (sscanf(line, "mouse_rclick %d %d", &x, &y) == 2) {
                emit(mfd, EV_ABS, ABS_X, clamp(x, 0, g_width));
                emit(mfd, EV_ABS, ABS_Y, clamp(y, 0, g_height));
                sync_ev(mfd);
                usleep(40000);
            }
            emit(mfd, EV_KEY, BTN_RIGHT, 1); sync_ev(mfd);
            usleep(70000);
            emit(mfd, EV_KEY, BTN_RIGHT, 0); sync_ev(mfd);
        } else if (mfd >= 0 && sscanf(line, "mouse_wheel %d", &delta) == 1) {
            emit(mfd, EV_REL, REL_WHEEL, delta);
            sync_ev(mfd);
        }
    }
    return 0;
}
