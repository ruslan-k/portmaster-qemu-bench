// guest/pm-vpad.c — Universal Virtual Gamepad + Mouse + Keyboard uinput daemon (v4: virtio-serial + FIFO)
// Static ARM64 build: aarch64-linux-gnu-gcc -O2 -static -Wall -Wextra -Werror -o pm-vpad.aarch64 guest/pm-vpad.c
//
// Configurable via environment variables:
//   VPAD_PERSONA (optional preset: "r36s", "retrogame", "h700", "muos", "rg40xxh", "tsps", "xbox360"; overridden by explicit VPAD_* vars)
//   VPAD_NAME    (default: "Microsoft X-Box 360 pad" for xbox, "GO-Super Gamepad" for nintendo)
//   VPAD_VENDOR  (default: "0x045e" for xbox, "0x484b" for nintendo)
//   VPAD_PRODUCT (default: "0x028e" for xbox, "0x1100" for nintendo)
//   VPAD_VERSION (default: "0x0114" for xbox, "0x0100" for nintendo)
//   VPAD_BUS     ("usb" or "host")
//   VPAD_LAYOUT  ("nintendo" [default] or "xbox" [1:1 Linux xpad 11-btn + analog triggers + hat])
//   VPAD_STICKS  ("2" [default], "1" [left stick only], or "0" [d-pad only handhelds like RG35XX/Brick])
//
// CLI flags (unprivileged, exit immediately without touching /dev/uinput):
//   --print-sdl-guid     Print 32-hex-char SDL2 joystick GUID for the resolved identity
//   --print-sdl-mapping  Print SDL_GAMECONTROLLERCONFIG lines (wildcard 0000 + SDL 2.26+ CRC16)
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
#include <stdint.h>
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

typedef struct {
    char           name[UINPUT_MAX_NAME_SIZE];
    unsigned short bustype;
    unsigned short vendor;
    unsigned short product;
    unsigned short version;
    int            xbox_layout;
    int            sticks;
} VpadIdentity;

static void resolve_vpad_identity(VpadIdentity *id) {
    memset(id, 0, sizeof(*id));
    int xbox = 0;
    const char *persona = getenv("VPAD_PERSONA");
    const char *def_name = NULL;
    unsigned short def_bus = BUS_HOST, def_vid = 0x484b, def_pid = 0x1100, def_ver = 0x0100;
    int def_sticks = 2;

    if (persona && *persona) {
        if (!strcmp(persona, "h700")) {
            def_name = "deeplay-keys"; def_bus = BUS_HOST; def_vid = 0x0001; def_pid = 0x0001; def_ver = 0x0100; def_sticks = 0; xbox = 0;
        } else if (!strcmp(persona, "muos")) {
            def_name = "muOS-Input-Source"; def_bus = BUS_HOST; def_vid = 0x0001; def_pid = 0x0001; def_ver = 0x0100; def_sticks = 2; xbox = 0;
        } else if (!strcmp(persona, "rg40xxh")) {
            def_name = "H700 Gamepad"; def_bus = BUS_HOST; def_vid = 0x484b; def_pid = 0x14df; def_ver = 0x0100; def_sticks = 2; xbox = 0;
        } else if (!strcmp(persona, "retrogame")) {
            def_name = "retrogame_joypad"; def_bus = BUS_HOST; def_vid = 0x484b; def_pid = 0x1101; def_ver = 0x0100; def_sticks = 2; xbox = 0;
        } else if (!strcmp(persona, "r36s")) {
            def_name = "GO-Super Gamepad"; def_bus = BUS_HOST; def_vid = 0x484b; def_pid = 0x1100; def_ver = 0x0100; def_sticks = 2; xbox = 0;
        } else if (!strcmp(persona, "tsps")) {
            def_name = "TRIMUI Player1"; def_bus = BUS_USB; def_vid = 0x045e; def_pid = 0x028e; def_ver = 0x0114; def_sticks = 2; xbox = 1;
        } else if (!strcmp(persona, "xbox360")) {
            def_name = "Microsoft X-Box 360 pad"; def_bus = BUS_USB; def_vid = 0x045e; def_pid = 0x028e; def_ver = 0x0114; def_sticks = 2; xbox = 1;
        }
    }

    const char *layout = getenv("VPAD_LAYOUT");
    if (layout && !strcmp(layout, "xbox")) xbox = 1;
    else if (layout && !strcmp(layout, "nintendo")) xbox = 0;

    if (!def_name) {
        def_name = xbox ? "Microsoft X-Box 360 pad" : "GO-Super Gamepad";
        def_bus  = xbox ? BUS_USB : BUS_HOST;
        def_vid  = xbox ? 0x045e : 0x484b;
        def_pid  = xbox ? 0x028e : 0x1100;
        def_ver  = xbox ? 0x0114 : 0x0100;
    }

    const char *name = getenv("VPAD_NAME");
    if (!name || !*name) name = def_name;
    snprintf(id->name, UINPUT_MAX_NAME_SIZE, "%s", name);
    for (size_t i = 0; id->name[i]; i++) {
        if (id->name[i] == ',') id->name[i] = ' ';
    }

    const char *bus_env = getenv("VPAD_BUS");
    id->bustype = def_bus;
    if (bus_env && !strcmp(bus_env, "usb")) id->bustype = BUS_USB;
    else if (bus_env && !strcmp(bus_env, "host")) id->bustype = BUS_HOST;
    else if (bus_env && *bus_env) id->bustype = (unsigned short)strtoul(bus_env, NULL, 0);

    id->vendor  = parse_hex_env("VPAD_VENDOR", def_vid);
    id->product = parse_hex_env("VPAD_PRODUCT", def_pid);
    id->version = parse_hex_env("VPAD_VERSION", def_ver);
    id->xbox_layout = xbox;
    id->sticks = def_sticks;

    const char *st_env = getenv("VPAD_STICKS");
    if (st_env && *st_env) {
        int sv = atoi(st_env);
        if (sv >= 0 && sv <= 2) id->sticks = sv;
    }
}

static uint16_t sdl_crc16(const char *s) {
    uint16_t crc = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
        crc ^= (uint16_t)(*p);
        for (int b = 0; b < 8; ++b) {
            if (crc & 1U) crc = (uint16_t)((crc >> 1) ^ 0xA001U);
            else crc >>= 1;
        }
    }
    return crc;
}

static void format_sdl_guid(const VpadIdentity *id, int include_crc, char out_hex[33]) {
    uint8_t g[16];
    memset(g, 0, sizeof(g));
    uint16_t crc = include_crc ? sdl_crc16(id->name) : 0U;
    g[0] = (uint8_t)(id->bustype & 0xFFU);
    g[1] = (uint8_t)((id->bustype >> 8) & 0xFFU);
    g[2] = (uint8_t)(crc & 0xFFU);
    g[3] = (uint8_t)((crc >> 8) & 0xFFU);
    g[4] = (uint8_t)(id->vendor & 0xFFU);
    g[5] = (uint8_t)((id->vendor >> 8) & 0xFFU);
    g[8] = (uint8_t)(id->product & 0xFFU);
    g[9] = (uint8_t)((id->product >> 8) & 0xFFU);
    g[12] = (uint8_t)(id->version & 0xFFU);
    g[13] = (uint8_t)((id->version >> 8) & 0xFFU);
    static const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < 16U; ++i) {
        out_hex[i * 2U]      = hex[(g[i] >> 4) & 0x0FU];
        out_hex[i * 2U + 1U] = hex[g[i] & 0x0FU];
    }
    out_hex[32] = '\0';
}

static void format_sdl_mapping(const VpadIdentity *id, int include_crc, char *out, size_t out_cap) {
    uint8_t key_bits[(KEY_MAX + 8) / 8];
    uint8_t abs_bits[(ABS_MAX + 8) / 8];
    memset(key_bits, 0, sizeof(key_bits));
    memset(abs_bits, 0, sizeof(abs_bits));
    if (id->xbox_layout) {
        for (size_t i = 0; i < sizeof(XBOX_BTNS) / sizeof(XBOX_BTNS[0]); i++) {
            int c = XBOX_BTNS[i];
            if ((c == BTN_THUMBL && id->sticks < 1) || (c == BTN_THUMBR && id->sticks < 2)) continue;
            key_bits[c >> 3] |= (uint8_t)(1U << (c & 7));
        }
    } else {
        for (size_t i = 0; i < sizeof(NINTENDO_BTNS) / sizeof(NINTENDO_BTNS[0]); i++) {
            int c = NINTENDO_BTNS[i];
            if ((c == BTN_THUMBL && id->sticks < 1) || (c == BTN_THUMBR && id->sticks < 2)) continue;
            key_bits[c >> 3] |= (uint8_t)(1U << (c & 7));
        }
    }
    if (id->sticks >= 1) { abs_bits[ABS_X >> 3] |= (uint8_t)(1U << (ABS_X & 7)); abs_bits[ABS_Y >> 3] |= (uint8_t)(1U << (ABS_Y & 7)); }
    if (id->xbox_layout) { abs_bits[ABS_Z >> 3] |= (uint8_t)(1U << (ABS_Z & 7)); abs_bits[ABS_RZ >> 3] |= (uint8_t)(1U << (ABS_RZ & 7)); }
    if (id->sticks >= 2) { abs_bits[ABS_RX >> 3] |= (uint8_t)(1U << (ABS_RX & 7)); abs_bits[ABS_RY >> 3] |= (uint8_t)(1U << (ABS_RY & 7)); }
    abs_bits[ABS_HAT0X >> 3] |= (uint8_t)(1U << (ABS_HAT0X & 7));
    abs_bits[ABS_HAT0Y >> 3] |= (uint8_t)(1U << (ABS_HAT0Y & 7));

    int btn_idx[KEY_MAX + 1], abs_idx[ABS_MAX + 1];
    for (int i = 0; i <= KEY_MAX; i++) btn_idx[i] = -1;
    for (int i = 0; i <= ABS_MAX; i++) abs_idx[i] = -1;
    int nb = 0;
    for (int c = BTN_JOYSTICK; c <= KEY_MAX; c++) {
        if (key_bits[c >> 3] & (1U << (c & 7))) btn_idx[c] = nb++;
    }
    for (int c = 0; c < BTN_JOYSTICK; c++) {
        if (key_bits[c >> 3] & (1U << (c & 7))) btn_idx[c] = nb++;
    }
    int na = 0;
    for (int c = 0; c < ABS_HAT0X; c++) {
        if (abs_bits[c >> 3] & (1U << (c & 7))) abs_idx[c] = na++;
    }

    char guid[33];
    format_sdl_guid(id, include_crc, guid);
    size_t pos = 0;
#define VP_APP(...) do { \
    if (pos < out_cap) { int _w = snprintf(out + pos, out_cap - pos, __VA_ARGS__); if (_w > 0) pos += (size_t)_w; } \
} while (0)
    VP_APP("%s,%.60s,", guid, id->name);
    if (id->xbox_layout) {
        if (btn_idx[BTN_SOUTH] >= 0) VP_APP("a:b%d,", btn_idx[BTN_SOUTH]);
        if (btn_idx[BTN_EAST]  >= 0) VP_APP("b:b%d,", btn_idx[BTN_EAST]);
        if (btn_idx[BTN_WEST]  >= 0) VP_APP("x:b%d,", btn_idx[BTN_WEST]);
        if (btn_idx[BTN_NORTH] >= 0) VP_APP("y:b%d,", btn_idx[BTN_NORTH]);
    } else {
        if (btn_idx[BTN_EAST]  >= 0) VP_APP("a:b%d,", btn_idx[BTN_EAST]);
        if (btn_idx[BTN_SOUTH] >= 0) VP_APP("b:b%d,", btn_idx[BTN_SOUTH]);
        if (btn_idx[BTN_NORTH] >= 0) VP_APP("x:b%d,", btn_idx[BTN_NORTH]);
        if (btn_idx[BTN_WEST]  >= 0) VP_APP("y:b%d,", btn_idx[BTN_WEST]);
    }
    if (btn_idx[BTN_SELECT] >= 0) VP_APP("back:b%d,", btn_idx[BTN_SELECT]);
    if (btn_idx[BTN_START]  >= 0) VP_APP("start:b%d,", btn_idx[BTN_START]);
    if (btn_idx[BTN_MODE]   >= 0) VP_APP("guide:b%d,", btn_idx[BTN_MODE]);
    if (btn_idx[BTN_TL]     >= 0) VP_APP("leftshoulder:b%d,", btn_idx[BTN_TL]);
    if (btn_idx[BTN_TR]     >= 0) VP_APP("rightshoulder:b%d,", btn_idx[BTN_TR]);
    if (btn_idx[BTN_THUMBL] >= 0) VP_APP("leftstick:b%d,", btn_idx[BTN_THUMBL]);
    if (btn_idx[BTN_THUMBR] >= 0) VP_APP("rightstick:b%d,", btn_idx[BTN_THUMBR]);
    if (abs_idx[ABS_Z]  >= 0) VP_APP("lefttrigger:a%d,", abs_idx[ABS_Z]);
    else if (btn_idx[BTN_TL2] >= 0) VP_APP("lefttrigger:b%d,", btn_idx[BTN_TL2]);
    if (abs_idx[ABS_RZ] >= 0) VP_APP("righttrigger:a%d,", abs_idx[ABS_RZ]);
    else if (btn_idx[BTN_TR2] >= 0) VP_APP("righttrigger:b%d,", btn_idx[BTN_TR2]);
    if (btn_idx[BTN_DPAD_UP] >= 0) {
        VP_APP("dpup:b%d,dpdown:b%d,dpleft:b%d,dpright:b%d,",
               btn_idx[BTN_DPAD_UP], btn_idx[BTN_DPAD_DOWN], btn_idx[BTN_DPAD_LEFT], btn_idx[BTN_DPAD_RIGHT]);
    } else {
        VP_APP("dpup:h0.1,dpright:h0.2,dpdown:h0.4,dpleft:h0.8,");
    }
    if (abs_idx[ABS_X]  >= 0) VP_APP("leftx:a%d,", abs_idx[ABS_X]);
    if (abs_idx[ABS_Y]  >= 0) VP_APP("lefty:a%d,", abs_idx[ABS_Y]);
    if (abs_idx[ABS_RX] >= 0) VP_APP("rightx:a%d,", abs_idx[ABS_RX]);
    if (abs_idx[ABS_RY] >= 0) VP_APP("righty:a%d,", abs_idx[ABS_RY]);
    VP_APP("platform:Linux,");
#undef VP_APP
}

static int create_gamepad(const VpadIdentity *id) {
    int fd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (fd < 0) return -1;

    ioctl(fd, UI_SET_EVBIT, EV_KEY);
    if (id->xbox_layout) {
        for (size_t i = 0; i < sizeof(XBOX_BTNS) / sizeof(XBOX_BTNS[0]); i++) {
            int c = XBOX_BTNS[i];
            if ((c == BTN_THUMBL && id->sticks < 1) || (c == BTN_THUMBR && id->sticks < 2)) continue;
            ioctl(fd, UI_SET_KEYBIT, c);
        }
    } else {
        for (size_t i = 0; i < sizeof(NINTENDO_BTNS) / sizeof(NINTENDO_BTNS[0]); i++) {
            int c = NINTENDO_BTNS[i];
            if ((c == BTN_THUMBL && id->sticks < 1) || (c == BTN_THUMBR && id->sticks < 2)) continue;
            ioctl(fd, UI_SET_KEYBIT, c);
        }
    }

    ioctl(fd, UI_SET_EVBIT, EV_ABS);
    if (id->sticks >= 1) {
        setup_abs(fd, ABS_X, -32768, 32767);
        setup_abs(fd, ABS_Y, -32768, 32767);
    }
    if (id->xbox_layout) setup_abs(fd, ABS_Z, 0, 255);
    if (id->sticks >= 2) {
        setup_abs(fd, ABS_RX, -32768, 32767);
        setup_abs(fd, ABS_RY, -32768, 32767);
    }
    if (id->xbox_layout) setup_abs(fd, ABS_RZ, 0, 255);
    setup_abs(fd, ABS_HAT0X, -1, 1);
    setup_abs(fd, ABS_HAT0Y, -1, 1);

    struct uinput_setup usetup = {0};
    snprintf(usetup.name, UINPUT_MAX_NAME_SIZE, "%s", id->name);
    usetup.id.bustype = id->bustype;
    usetup.id.vendor  = id->vendor;
    usetup.id.product = id->product;
    usetup.id.version = id->version;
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

int main(int argc, char **argv) {
    VpadIdentity vid;
    resolve_vpad_identity(&vid);
    g_xbox_layout = vid.xbox_layout;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--print-sdl-guid")) {
            char guid[33];
            format_sdl_guid(&vid, 0, guid);
            puts(guid);
            return 0;
        }
        if (!strcmp(argv[i], "--print-sdl-mapping")) {
            char m0[512], m1[512];
            format_sdl_mapping(&vid, 0, m0, sizeof(m0));
            format_sdl_mapping(&vid, 1, m1, sizeof(m1));
            printf("%s\n%s\n", m0, m1);
            return 0;
        }
    }

    g_width = parse_int_env("VPAD_WIDTH", 640);
    g_height = parse_int_env("VPAD_HEIGHT", 480);
    const char *port_name = getenv("VPAD_PORT");
    if (!port_name || !*port_name) port_name = "org.portmaster.vpad";
    const char *fifo_path = getenv("VPAD_FIFO");
    if (!fifo_path || !*fifo_path) fifo_path = "/run/pm-vpad.fifo";

    int gfd = create_gamepad(&vid);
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
