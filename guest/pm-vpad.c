// guest/pm-vpad.c — Universal Virtual Gamepad + Mouse + Keyboard uinput daemon (v4: virtio-serial + FIFO)
// Static ARM64 build: aarch64-linux-gnu-gcc -O2 -static -Wall -Wextra -Werror -o pm-vpad.aarch64 guest/pm-vpad.c
//
// Configurable via environment variables:
//   VPAD_NAME    (default: "Microsoft X-Box 360 pad" for xbox, "GO-Super Gamepad" for nintendo)
//   VPAD_VENDOR  (default: "0x045e" for xbox, "0x484b" for nintendo)
//   VPAD_PRODUCT (default: "0x028e" for xbox, "0x1100" for nintendo)
//   VPAD_VERSION (default: "0x0114" for xbox, "0x0100" for nintendo)
//   VPAD_BUS     ("usb" or "host")
//   VPAD_LAYOUT  ("nintendo" [default] or "xbox" [1:1 Linux xpad 11-btn + analog triggers + hat])
//   VPAD_STICKS  ("2" [default], "1" [left stick only], or "0" [d-pad only handhelds like RG35XX/Brick])
//   VPAD_WIDTH   (default: "640")
//   VPAD_HEIGHT  (default: "480")
//   VPAD_PORT    (default: "org.portmaster.vpad")
//   VPAD_FIFO    (default: "/run/pm-vpad.fifo")
//
// Control transports (both active simultaneously via poll()):
//   1. Direct <1ms QEMU virtio-serial port: /dev/virtio-ports/org.portmaster.vpad (or /sys/class/virtio-ports scan)
//   2. Guest FIFO fallback: /run/pm-vpad.fifo
//
// Commands:
//   ping (replies PONG) | sync (replies OK)
//   tap BTN [ms] | down BTN | up BTN | chord B1 B2 [ms]
//   stick L|R x y [ms] | dpad x y [ms] | trigger L|R 0..255 [ms]
//   key NAME [ms] | kdown NAME | kup NAME
//   mouse_move x y | mouse_click x y | mouse_rclick [x y] | mouse_wheel delta
//   reset
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input-event-codes.h>
#include <linux/uinput.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int g_width = 640;
static int g_height = 480;
static int g_xbox_layout = 0;

static const int NINTENDO_BTNS[] = {
    BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST, BTN_TL, BTN_TR,
    BTN_TL2, BTN_TR2, BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR,
    BTN_DPAD_UP, BTN_DPAD_DOWN, BTN_DPAD_LEFT, BTN_DPAD_RIGHT
};

// Standard Linux xpad Xbox 360 layout (exact 11 buttons + ABS_Z/ABS_RZ triggers + ABS_HAT0X/Y)
static const int XBOX_BTNS[] = {
    BTN_SOUTH, BTN_EAST, BTN_WEST, BTN_NORTH, BTN_TL, BTN_TR,
    BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR
};

typedef struct {
    const char *name;
    int code;
} KeyMap;

static const KeyMap KEY_TABLE[] = {
    {"ESC", KEY_ESC}, {"ESCAPE", KEY_ESC}, {"ENTER", KEY_ENTER}, {"RETURN", KEY_ENTER},
    {"SPACE", KEY_SPACE}, {"TAB", KEY_TAB}, {"BACKSPACE", KEY_BACKSPACE},
    {"UP", KEY_UP}, {"DOWN", KEY_DOWN}, {"LEFT", KEY_LEFT}, {"RIGHT", KEY_RIGHT},
    {"LSHIFT", KEY_LEFTSHIFT}, {"RSHIFT", KEY_RIGHTSHIFT},
    {"LCTRL", KEY_LEFTCTRL}, {"RCTRL", KEY_RIGHTCTRL},
    {"LALT", KEY_LEFTALT}, {"RALT", KEY_RIGHTALT},
    {"A", KEY_A}, {"B", KEY_B}, {"C", KEY_C}, {"D", KEY_D}, {"E", KEY_E},
    {"F", KEY_F}, {"G", KEY_G}, {"H", KEY_H}, {"I", KEY_I}, {"J", KEY_J},
    {"K", KEY_K}, {"L", KEY_L}, {"M", KEY_M}, {"N", KEY_N}, {"O", KEY_O},
    {"P", KEY_P}, {"Q", KEY_Q}, {"R", KEY_R}, {"S", KEY_S}, {"T", KEY_T},
    {"U", KEY_U}, {"V", KEY_V}, {"W", KEY_W}, {"X", KEY_X}, {"Y", KEY_Y}, {"Z", KEY_Z},
    {"0", KEY_0}, {"1", KEY_1}, {"2", KEY_2}, {"3", KEY_3}, {"4", KEY_4},
    {"5", KEY_5}, {"6", KEY_6}, {"7", KEY_7}, {"8", KEY_8}, {"9", KEY_9},
    {"F1", KEY_F1}, {"F2", KEY_F2}, {"F3", KEY_F3}, {"F4", KEY_F4},
    {"F5", KEY_F5}, {"F6", KEY_F6}, {"F7", KEY_F7}, {"F8", KEY_F8},
    {"F9", KEY_F9}, {"F10", KEY_F10}, {"F11", KEY_F11}, {"F12", KEY_F12},
    {NULL, -1}
};

static void emit(int fd, int type, int code, int val) {
    struct input_event ie = { .type = type, .code = code, .value = val };
    if (write(fd, &ie, sizeof(ie)) < 0) {}
}

static void sync_ev(int fd) { emit(fd, EV_SYN, SYN_REPORT, 0); }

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

static int map_key(const char *name) {
    char up[32];
    size_t n = strlen(name);
    if (n >= sizeof(up)) n = sizeof(up) - 1;
    for (size_t i = 0; i < n; i++) up[i] = (char)toupper((unsigned char)name[i]);
    up[n] = '\0';
    for (size_t i = 0; KEY_TABLE[i].name != NULL; i++) {
        if (!strcmp(up, KEY_TABLE[i].name)) return KEY_TABLE[i].code;
    }
    return -1;
}

static int emit_pad_action(int gfd, const char *name, int pressed) {
    if (g_xbox_layout) {
        if (!strcmp(name, "A")) { emit(gfd, EV_KEY, BTN_SOUTH, pressed); return 1; }
        if (!strcmp(name, "B")) { emit(gfd, EV_KEY, BTN_EAST, pressed); return 1; }
        if (!strcmp(name, "X")) { emit(gfd, EV_KEY, BTN_WEST, pressed); return 1; }
        if (!strcmp(name, "Y")) { emit(gfd, EV_KEY, BTN_NORTH, pressed); return 1; }
        if (!strcmp(name, "L1") || !strcmp(name, "LB")) { emit(gfd, EV_KEY, BTN_TL, pressed); return 1; }
        if (!strcmp(name, "R1") || !strcmp(name, "RB")) { emit(gfd, EV_KEY, BTN_TR, pressed); return 1; }
        if (!strcmp(name, "L2") || !strcmp(name, "LT")) { emit(gfd, EV_ABS, ABS_Z, pressed ? 255 : 0); return 1; }
        if (!strcmp(name, "R2") || !strcmp(name, "RT")) { emit(gfd, EV_ABS, ABS_RZ, pressed ? 255 : 0); return 1; }
        if (!strcmp(name, "L3") || !strcmp(name, "LS")) { emit(gfd, EV_KEY, BTN_THUMBL, pressed); return 1; }
        if (!strcmp(name, "R3") || !strcmp(name, "RS")) { emit(gfd, EV_KEY, BTN_THUMBR, pressed); return 1; }
        if (!strcmp(name, "SELECT") || !strcmp(name, "BACK")) { emit(gfd, EV_KEY, BTN_SELECT, pressed); return 1; }
        if (!strcmp(name, "START")) { emit(gfd, EV_KEY, BTN_START, pressed); return 1; }
        if (!strcmp(name, "GUIDE") || !strcmp(name, "MODE") || !strcmp(name, "MENU")) { emit(gfd, EV_KEY, BTN_MODE, pressed); return 1; }
        if (!strcmp(name, "UP"))    { emit(gfd, EV_ABS, ABS_HAT0Y, pressed ? -1 : 0); return 1; }
        if (!strcmp(name, "DOWN"))  { emit(gfd, EV_ABS, ABS_HAT0Y, pressed ? 1 : 0); return 1; }
        if (!strcmp(name, "LEFT"))  { emit(gfd, EV_ABS, ABS_HAT0X, pressed ? -1 : 0); return 1; }
        if (!strcmp(name, "RIGHT")) { emit(gfd, EV_ABS, ABS_HAT0X, pressed ? 1 : 0); return 1; }
        return 0;
    }

    if (!strcmp(name, "A")) { emit(gfd, EV_KEY, BTN_EAST, pressed); return 1; }
    if (!strcmp(name, "B")) { emit(gfd, EV_KEY, BTN_SOUTH, pressed); return 1; }
    if (!strcmp(name, "X")) { emit(gfd, EV_KEY, BTN_NORTH, pressed); return 1; }
    if (!strcmp(name, "Y")) { emit(gfd, EV_KEY, BTN_WEST, pressed); return 1; }
    if (!strcmp(name, "L1") || !strcmp(name, "LB")) { emit(gfd, EV_KEY, BTN_TL, pressed); return 1; }
    if (!strcmp(name, "R1") || !strcmp(name, "RB")) { emit(gfd, EV_KEY, BTN_TR, pressed); return 1; }
    if (!strcmp(name, "L2") || !strcmp(name, "LT")) { emit(gfd, EV_KEY, BTN_TL2, pressed); return 1; }
    if (!strcmp(name, "R2") || !strcmp(name, "RT")) { emit(gfd, EV_KEY, BTN_TR2, pressed); return 1; }
    if (!strcmp(name, "L3") || !strcmp(name, "LS")) { emit(gfd, EV_KEY, BTN_THUMBL, pressed); return 1; }
    if (!strcmp(name, "R3") || !strcmp(name, "RS")) { emit(gfd, EV_KEY, BTN_THUMBR, pressed); return 1; }
    if (!strcmp(name, "SELECT") || !strcmp(name, "BACK")) { emit(gfd, EV_KEY, BTN_SELECT, pressed); return 1; }
    if (!strcmp(name, "START")) { emit(gfd, EV_KEY, BTN_START, pressed); return 1; }
    if (!strcmp(name, "GUIDE") || !strcmp(name, "MODE") || !strcmp(name, "MENU")) { emit(gfd, EV_KEY, BTN_MODE, pressed); return 1; }
    if (!strcmp(name, "UP"))    { emit(gfd, EV_KEY, BTN_DPAD_UP, pressed); return 1; }
    if (!strcmp(name, "DOWN"))  { emit(gfd, EV_KEY, BTN_DPAD_DOWN, pressed); return 1; }
    if (!strcmp(name, "LEFT"))  { emit(gfd, EV_KEY, BTN_DPAD_LEFT, pressed); return 1; }
    if (!strcmp(name, "RIGHT")) { emit(gfd, EV_KEY, BTN_DPAD_RIGHT, pressed); return 1; }
    return 0;
}

static int create_gamepad(void) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (fd < 0) return -1;

    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    if (g_xbox_layout) {
        for (size_t i = 0; i < sizeof(XBOX_BTNS) / sizeof(XBOX_BTNS[0]); i++)
            ioctl(fd, UI_SET_KEYBIT, XBOX_BTNS[i]);
    } else {
        for (size_t i = 0; i < sizeof(NINTENDO_BTNS) / sizeof(NINTENDO_BTNS[0]); i++)
            ioctl(fd, UI_SET_KEYBIT, NINTENDO_BTNS[i]);
    }

    ioctl(fd, UI_SET_EVBIT, EV_ABS);
    int sticks = 2;
    const char *st_env = getenv("VPAD_STICKS");
    if (st_env && *st_env) {
        int sv = atoi(st_env);
        if (sv >= 0 && sv <= 2) sticks = sv;
    }
    if (sticks >= 1) {
        setup_abs(fd, ABS_X, -32768, 32767);
        setup_abs(fd, ABS_Y, -32768, 32767);
    }
    if (g_xbox_layout) setup_abs(fd, ABS_Z, 0, 255);
    if (sticks >= 2) {
        setup_abs(fd, ABS_RX, -32768, 32767);
        setup_abs(fd, ABS_RY, -32768, 32767);
    }
    if (g_xbox_layout) setup_abs(fd, ABS_RZ, 0, 255);
    setup_abs(fd, ABS_HAT0X, -1, 1);
    setup_abs(fd, ABS_HAT0Y, -1, 1);

    const char *name = getenv("VPAD_NAME");
    if (!name || !*name) name = g_xbox_layout ? "Microsoft X-Box 360 pad" : "GO-Super Gamepad";

    const char *bus_env = getenv("VPAD_BUS");
    unsigned short bustype = g_xbox_layout ? BUS_USB : BUS_HOST;
    if (bus_env && !strcmp(bus_env, "usb")) bustype = BUS_USB;
    else if (bus_env && !strcmp(bus_env, "host")) bustype = BUS_HOST;

    struct uinput_setup usetup = {0};
    snprintf(usetup.name, UINPUT_MAX_NAME_SIZE, "%s", name);
    usetup.id.bustype = bustype;
    usetup.id.vendor  = parse_hex_env("VPAD_VENDOR", g_xbox_layout ? 0x045e : 0x484b);
    usetup.id.product = parse_hex_env("VPAD_PRODUCT", g_xbox_layout ? 0x028e : 0x1100);
    usetup.id.version = parse_hex_env("VPAD_VERSION", g_xbox_layout ? 0x0114 : 0x0100);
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
    usetup.id.vendor  = 0x484b;
    usetup.id.product = 0x1101;
    usetup.id.version = 0x0100;
    ioctl(fd, UI_DEV_SETUP, &usetup);
    ioctl(fd, UI_DEV_CREATE);
    return fd;
}

static int create_keyboard(void) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (fd < 0) return -1;

    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    for (size_t i = 0; KEY_TABLE[i].name != NULL; i++)
        ioctl(fd, UI_SET_KEYBIT, KEY_TABLE[i].code);

    struct uinput_setup usetup = {0};
    snprintf(usetup.name, UINPUT_MAX_NAME_SIZE, "PortMaster Virtual Keyboard");
    usetup.id.bustype = BUS_USB;
    usetup.id.vendor  = 0x484b;
    usetup.id.product = 0x1102;
    usetup.id.version = 0x0100;
    ioctl(fd, UI_DEV_SETUP, &usetup);
    ioctl(fd, UI_DEV_CREATE);
    return fd;
}

static void reset_all(int gfd, int mfd, int kfd) {
    if (g_xbox_layout) {
        for (size_t i = 0; i < sizeof(XBOX_BTNS) / sizeof(XBOX_BTNS[0]); i++)
            emit(gfd, EV_KEY, XBOX_BTNS[i], 0);
        emit(gfd, EV_ABS, ABS_Z, 0);
        emit(gfd, EV_ABS, ABS_RZ, 0);
    } else {
        for (size_t i = 0; i < sizeof(NINTENDO_BTNS) / sizeof(NINTENDO_BTNS[0]); i++)
            emit(gfd, EV_KEY, NINTENDO_BTNS[i], 0);
    }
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
    if (kfd >= 0) {
        for (size_t i = 0; KEY_TABLE[i].name != NULL; i++)
            emit(kfd, EV_KEY, KEY_TABLE[i].code, 0);
        sync_ev(kfd);
    }
}

// Discover virtio-serial device node by port name (works even without udev symlinks)
static int open_virtio_port(const char *port_name) {
    char path[320];
    snprintf(path, sizeof(path), "/dev/virtio-ports/%s", port_name);
    int fd = open(path, O_RDWR | O_NONBLOCK);
    if (fd >= 0) return fd;

    DIR *d = opendir("/sys/class/virtio-ports");
    if (!d) return -1;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        if (strncmp(de->d_name, "vport", 5) != 0) continue;
        char npath[320], buf[128];
        snprintf(npath, sizeof(npath), "/sys/class/virtio-ports/%s/name", de->d_name);
        FILE *f = fopen(npath, "r");
        if (!f) continue;
        if (fgets(buf, sizeof(buf), f)) {
            buf[strcspn(buf, "\r\n")] = '\0';
            if (!strcmp(buf, port_name)) {
                fclose(f);
                snprintf(path, sizeof(path), "/dev/%s", de->d_name);
                closedir(d);
                return open(path, O_RDWR | O_NONBLOCK);
            }
        }
        fclose(f);
    }
    closedir(d);
    return -1;
}

static void handle_line(int gfd, int mfd, int kfd, int reply_fd, const char *line) {
    char b1[24], b2[24], side[8];
    int ms = 120, x = 0, y = 0, hold_ms = 0, delta = 0, val = 0;

    while (*line == ' ' || *line == '\t') line++;
    if (!*line) return;

    if (!strncmp(line, "ping", 4)) {
        if (reply_fd >= 0) { if (write(reply_fd, "PONG\n", 5) < 0) {} }
    } else if (!strncmp(line, "sync", 4)) {
        if (reply_fd >= 0) { if (write(reply_fd, "OK\n", 3) < 0) {} }
    } else if (!strncmp(line, "reset", 5)) {
        reset_all(gfd, mfd, kfd);
    } else if (sscanf(line, "tap %23s %d", b1, &ms) >= 1) {
        if (emit_pad_action(gfd, b1, 1)) {
            sync_ev(gfd);
            usleep(ms * 1000);
            emit_pad_action(gfd, b1, 0);
            sync_ev(gfd);
        }
    } else if (sscanf(line, "down %23s", b1) == 1) {
        if (emit_pad_action(gfd, b1, 1)) sync_ev(gfd);
    } else if (sscanf(line, "up %23s", b1) == 1) {
        if (emit_pad_action(gfd, b1, 0)) sync_ev(gfd);
    } else if (sscanf(line, "chord %23s %23s %d", b1, b2, &ms) >= 2) {
        int ok1 = emit_pad_action(gfd, b1, 1);
        int ok2 = emit_pad_action(gfd, b2, 1);
        if (ok1 && ok2) {
            sync_ev(gfd);
            usleep(ms * 1000);
            emit_pad_action(gfd, b1, 0);
            emit_pad_action(gfd, b2, 0);
            sync_ev(gfd);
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
    } else if (sscanf(line, "trigger %7s %d %d", side, &val, &hold_ms) >= 2) {
        int ax = (side[0] == 'R') ? ABS_RZ : ABS_Z;
        if (g_xbox_layout) {
            emit(gfd, EV_ABS, ax, clamp(val, 0, 255));
            sync_ev(gfd);
            if (hold_ms > 0) {
                usleep(hold_ms * 1000);
                emit(gfd, EV_ABS, ax, 0); sync_ev(gfd);
            }
        } else {
            int code = (side[0] == 'R') ? BTN_TR2 : BTN_TL2;
            emit(gfd, EV_KEY, code, val > 127 ? 1 : 0);
            sync_ev(gfd);
            if (hold_ms > 0) {
                usleep(hold_ms * 1000);
                emit(gfd, EV_KEY, code, 0); sync_ev(gfd);
            }
        }
    } else if (sscanf(line, "dpad %d %d %d", &x, &y, &hold_ms) >= 2) {
        emit(gfd, EV_ABS, ABS_HAT0X, clamp(x, -1, 1));
        emit(gfd, EV_ABS, ABS_HAT0Y, clamp(y, -1, 1));
        sync_ev(gfd);
        if (hold_ms > 0) {
            usleep(hold_ms * 1000);
            emit(gfd, EV_ABS, ABS_HAT0X, 0); emit(gfd, EV_ABS, ABS_HAT0Y, 0); sync_ev(gfd);
        }
    } else if (kfd >= 0 && sscanf(line, "key %23s %d", b1, &ms) >= 1) {
        int kc = map_key(b1);
        if (kc >= 0) {
            emit(kfd, EV_KEY, kc, 1); sync_ev(kfd);
            usleep(ms * 1000);
            emit(kfd, EV_KEY, kc, 0); sync_ev(kfd);
        }
    } else if (kfd >= 0 && sscanf(line, "kdown %23s", b1) == 1) {
        int kc = map_key(b1);
        if (kc >= 0) { emit(kfd, EV_KEY, kc, 1); sync_ev(kfd); }
    } else if (kfd >= 0 && sscanf(line, "kup %23s", b1) == 1) {
        int kc = map_key(b1);
        if (kc >= 0) { emit(kfd, EV_KEY, kc, 0); sync_ev(kfd); }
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

typedef struct {
    char buf[1024];
    size_t len;
} LineBuf;

static int drain_fd(int fd, LineBuf *lb, int gfd, int mfd, int kfd, int reply_fd) {
    char tmp[512];
    int got_data = 0;
    for (;;) {
        ssize_t n = read(fd, tmp, sizeof(tmp));
        if (n > 0) {
            got_data = 1;
            for (ssize_t i = 0; i < n; i++) {
                char c = tmp[i];
                if (c == '\n' || c == '\r') {
                    if (lb->len > 0) {
                        lb->buf[lb->len] = '\0';
                        handle_line(gfd, mfd, kfd, reply_fd, lb->buf);
                        lb->len = 0;
                    }
                } else if (lb->len + 1 < sizeof(lb->buf)) {
                    lb->buf[lb->len++] = c;
                }
            }
        } else if (n == 0) {
            return got_data ? 1 : 0;
        } else {
            if (errno == EAGAIN || errno == EWOULDBLOCK) return got_data ? 1 : 2;
            return -1;
        }
    }
}

int main(void) {
    g_width = parse_int_env("VPAD_WIDTH", 640);
    g_height = parse_int_env("VPAD_HEIGHT", 480);
    const char *layout = getenv("VPAD_LAYOUT");
    if (layout && !strcmp(layout, "xbox")) g_xbox_layout = 1;
    const char *port_name = getenv("VPAD_PORT");
    if (!port_name || !*port_name) port_name = "org.portmaster.vpad";
    const char *fifo_path = getenv("VPAD_FIFO");
    if (!fifo_path || !*fifo_path) fifo_path = "/run/pm-vpad.fifo";

    int gfd = create_gamepad();
    if (gfd < 0) return 1;
    int mfd = create_mouse();
    int kfd = create_keyboard();

    unlink(fifo_path);
    mkfifo(fifo_path, 0666);
    chmod(fifo_path, 0666);
    int fifo = open(fifo_path, O_RDWR | O_NONBLOCK);
    int vfd = open_virtio_port(port_name);

    LineBuf fifo_lb = {0}, vport_lb = {0};
    int vport_idle_backoff = 0;

    for (;;) {
        if (vfd < 0 && !vport_idle_backoff) {
            vfd = open_virtio_port(port_name);
        }

        struct pollfd pfds[2];
        int nfds = 0;
        pfds[nfds].fd = fifo;
        pfds[nfds].events = POLLIN;
        nfds++;

        int v_idx = -1;
        if (vfd >= 0 && !vport_idle_backoff) {
            v_idx = nfds;
            pfds[nfds].fd = vfd;
            pfds[nfds].events = POLLIN;
            nfds++;
        }

        int timeout_ms = (vport_idle_backoff || vfd < 0) ? 15 : 500;
        int pr = poll(pfds, (nfds_t)nfds, timeout_ms);

        if (vport_idle_backoff) vport_idle_backoff = 0;
        if (pr <= 0) continue;

        if (pfds[0].revents & POLLIN) {
            drain_fd(fifo, &fifo_lb, gfd, mfd, kfd, -1);
        }
        if (v_idx >= 0) {
            short re = pfds[v_idx].revents;
            if (re & POLLIN) {
                int r = drain_fd(vfd, &vport_lb, gfd, mfd, kfd, vfd);
                if (r == 0) {
                    vport_lb.len = 0;
                    vport_idle_backoff = 1;
                } else if (r < 0) {
                    close(vfd);
                    vfd = -1;
                    vport_lb.len = 0;
                    vport_idle_backoff = 1;
                }
            } else if (re & (POLLHUP | POLLERR | POLLNVAL)) {
                vport_lb.len = 0;
                if (re & (POLLERR | POLLNVAL)) {
                    close(vfd);
                    vfd = -1;
                }
                vport_idle_backoff = 1;
            }
        }
    }
    return 0;
}
