/*
 * lidar-efr32: drive the Echo Plus 2nd Gen EFR32 radio from the SoC.
 *
 * Subcommands:
 *   run                 leave the Gecko bootloader, start the application and
 *                       hold RESET_N high until the process is killed
 *   flash <file.gbl>    upload a GBL through the bootloader's XMODEM upload
 *   version             ask the running application for its Spinel NCP version
 *   probe               print which firmware answers: openthread, ezsp,
 *                       bootloader or none (UART only)
 *   bridge <port>       relay one TCP client raw to the UART (UART only) and
 *                       keep a passive Zigbee network map from the NCP's
 *                       replies (see zigbee_tap.h)
 *   tap-decode          decode NCP-to-host bytes from stdin and print the map
 *                       JSON (touches no hardware; for tests)
 *   gbl-check <file>    validate a GBL image; exit 0 valid, 1 invalid with the
 *                       reason on stderr (touches no hardware)
 *
 * RESET_N has no pull-up: closing the GPIO handle returns the line to input
 * and holds the chip in reset, so `run` must stay alive for as long as the
 * application should keep running.  `version` therefore touches the UART only,
 * so it works while that holder owns the lines.
 *
 * The radio shares uart2 with the EFR32's Gecko bootloader.  It runs without
 * hardware flow control; both the bootloader menu and the OpenThread RCP on
 * this port work with crtscts off.  The UART device can be overridden with
 * LIDAR_EFR32_UART for host tests.
 *
 * The bridge writes the Zigbee map to LIDAR_EFR32_MAP, default
 * /run/libreecho/zigbee-map.json, at most every two seconds while it changes.
 * An empty LIDAR_EFR32_MAP turns the map off.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <linux/gpio.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#include "zigbee_tap.h"

#define SWCLK_LINE 1
#define RESET_LINE 13
#define BOOTLOADER_BANNER "BL >"
#define BOOTLOADER_PROBES 3

#define XMODEM_ACK 0x06
#define XMODEM_NAK 0x15
#define XMODEM_CAN 0x18
#define XMODEM_RETRIES 10

static int chip_fd = -1;
static int swclk_fd = -1;
static int reset_fd = -1;
static int uart_fd = -1;

static void die(const char *what) {
    fprintf(stderr, "lidar-efr32: %s: %s\n", what, strerror(errno));
    exit(1);
}

/*
 * Both lines are requested high.  RESET_N has no pull-up and SWCLK low parks
 * the chip in its bootloader, so a request at the kernel's default of 0 would
 * reset the radio on every subcommand, including the `version` probe.
 */
static int request_line(unsigned int line) {
    struct gpiohandle_request req;
    memset(&req, 0, sizeof(req));
    req.lineoffsets[0] = line;
    req.lines = 1;
    req.flags = GPIOHANDLE_REQUEST_OUTPUT;
    req.default_values[0] = 1;
    strncpy(req.consumer_label, "lidar-efr32", sizeof(req.consumer_label) - 1);
    if (ioctl(chip_fd, GPIO_GET_LINEHANDLE_IOCTL, &req) < 0)
        return -1;
    return req.fd;
}

static void gpio_set(int fd, int value) {
    struct gpiohandle_data data;
    memset(&data, 0, sizeof(data));
    data.values[0] = value ? 1 : 0;
    if (ioctl(fd, GPIOHANDLE_SET_LINE_VALUES_IOCTL, &data) < 0)
        die("gpio set");
}

static void hold_lines(void) {
    /* Closing either handle returns the line to input; RESET_N has no pull-up,
     * so the chip would drop into reset.  Stay alive with both held high. */
    for (;;)
        pause();
}

static void open_gpio(void) {
    chip_fd = open("/dev/gpiochip0", O_RDONLY | O_CLOEXEC);
    if (chip_fd < 0)
        die("open /dev/gpiochip0");
    swclk_fd = request_line(SWCLK_LINE);
    if (swclk_fd < 0)
        die("request EFR32_SWCLK");
    reset_fd = request_line(RESET_LINE);
    if (reset_fd < 0)
        die("request EFR32_RESET_N");
}

static void open_uart(void) {
    struct termios tio;
    const char *path = getenv("LIDAR_EFR32_UART");
    if (!path || !*path)
        path = "/dev/ttyS2";
    uart_fd = open(path, O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (uart_fd < 0)
        die(path);
    if (tcgetattr(uart_fd, &tio) < 0)
        die("tcgetattr");
    cfmakeraw(&tio);
    cfsetispeed(&tio, B115200);
    cfsetospeed(&tio, B115200);
    tio.c_cflag |= CLOCAL | CREAD;
    tio.c_cflag &= ~CRTSCTS;
    tio.c_iflag &= ~(IXON | IXOFF);
    tio.c_cc[VMIN] = 0;
    tio.c_cc[VTIME] = 1;
    if (tcsetattr(uart_fd, TCSANOW, &tio) < 0)
        die("tcsetattr");
    tcflush(uart_fd, TCIOFLUSH);
}

static int read_byte(int timeout_ms) {
    struct pollfd pfd = {.fd = uart_fd, .events = POLLIN};
    unsigned char byte;
    int ready = poll(&pfd, 1, timeout_ms);
    if (ready <= 0)
        return -1;
    if (read(uart_fd, &byte, 1) != 1)
        return -1;
    return byte;
}

static void write_all(const void *data, size_t size) {
    const unsigned char *cursor = data;
    while (size) {
        ssize_t written = write(uart_fd, cursor, size);
        if (written < 0) {
            if (errno == EINTR)
                continue;
            die("uart write");
        }
        cursor += written;
        size -= (size_t)written;
    }
}

static void reset_chip(int bootloader) {
    gpio_set(swclk_fd, bootloader ? 0 : 1);
    usleep(300000);
    gpio_set(reset_fd, 0);
    usleep(100000);
    gpio_set(reset_fd, 1);
    usleep(bootloader ? 700000 : 1500000);
}

static int bootloader_answers(void) {
    char buffer[128];
    size_t used = 0;
    usleep(200000);
    write_all("\r", 1);
    for (int i = 0; i < 40; i++) {
        int byte = read_byte(100);
        if (byte < 0)
            continue;
        if (used + 1 < sizeof(buffer))
            buffer[used++] = (char)byte;
    }
    buffer[used] = '\0';
    return strstr(buffer, BOOTLOADER_BANNER) != NULL;
}

static uint16_t crc16_ccitt(const unsigned char *data, size_t size) {
    uint16_t crc = 0;
    for (size_t i = 0; i < size; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int bit = 0; bit < 8; bit++)
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
    }
    return crc;
}

/* 0 on `expected`, 1 on NAK, -1 on CAN or timeout. */
static int wait_for(unsigned char expected, int timeout_ms) {
    for (int waited = 0; waited < timeout_ms; waited += 10) {
        int byte = read_byte(10);
        if (byte == expected)
            return 0;
        if (byte == XMODEM_NAK)
            return 1;
        if (byte == XMODEM_CAN)
            return -1;
    }
    return -1;
}

static int send_until_ack(const unsigned char *data, size_t size) {
    for (int attempt = 0; attempt < XMODEM_RETRIES; attempt++) {
        write_all(data, size);
        int answer = wait_for(XMODEM_ACK, 10000);
        if (answer <= 0)
            return answer;
    }
    return -1;
}

static int xmodem_send(const unsigned char *data, size_t size) {
    unsigned char frame[3 + 128 + 2];
    uint8_t sequence = 1;
    size_t offset = 0;
    if (wait_for('C', 10000) != 0)
        return -1;
    while (offset < size) {
        size_t chunk = size - offset < 128 ? size - offset : 128;
        memset(frame, 0x1a, sizeof(frame));
        frame[0] = 0x01;
        frame[1] = sequence;
        frame[2] = (unsigned char)~sequence;
        memcpy(frame + 3, data + offset, chunk);
        uint16_t crc = crc16_ccitt(frame + 3, 128);
        frame[131] = (unsigned char)(crc >> 8);
        frame[132] = (unsigned char)(crc & 0xff);
        if (send_until_ack(frame, sizeof(frame)) != 0)
            return -1;
        offset += chunk;
        sequence++;
    }
    return send_until_ack((const unsigned char *)"\x04", 1);
}

static unsigned char *read_file(const char *path, size_t *size) {
    FILE *file = fopen(path, "rb");
    unsigned char *data;
    long length;
    if (!file)
        die(path);
    if (fseek(file, 0, SEEK_END) != 0 || (length = ftell(file)) < 0 || fseek(file, 0, SEEK_SET) != 0)
        die("read firmware");
    data = malloc((size_t)length);
    if (!data || fread(data, 1, (size_t)length, file) != (size_t)length)
        die("read firmware");
    fclose(file);
    *size = (size_t)length;
    return data;
}

/* ---- probe -------------------------------------------------------- */

static size_t collect(unsigned char *buffer, size_t capacity, int milliseconds) {
    size_t used = 0;
    for (int waited = 0; waited < milliseconds; waited += 20) {
        int byte = read_byte(20);
        if (byte >= 0 && used < capacity)
            buffer[used++] = (unsigned char)byte;
    }
    return used;
}

static int contains(const unsigned char *buffer, size_t size, const char *needle) {
    size_t length = strlen(needle);
    for (size_t i = 0; i + length <= size; i++)
        if (memcmp(buffer + i, needle, length) == 0)
            return 1;
    return 0;
}

/* An ASH RSTACK frame starts with control byte 0xC1 (at the start of the
 * reply or right after a 0x7E flag or 0x1A cancel) and ends with a 0x7E. */
static int has_rstack(const unsigned char *buffer, size_t size) {
    for (size_t i = 0; i < size; i++) {
        if (buffer[i] != 0xc1)
            continue;
        if (i != 0 && buffer[i - 1] != 0x7e && buffer[i - 1] != 0x1a)
            continue;
        for (size_t j = i + 1; j < size; j++)
            if (buffer[j] == 0x7e)
                return 1;
    }
    return 0;
}

static const char *probe_firmware(void) {
    static const unsigned char spinel[] = {0x7e, 0x81, 0x02, 0x02, 0x8e, 0x80, 0x7e};
    static const unsigned char ash_rst[] = {0x1a, 0xc0, 0x38, 0xbc, 0x7e};
    unsigned char reply[512];
    size_t size;

    tcflush(uart_fd, TCIOFLUSH);
    write_all(spinel, sizeof(spinel));
    size = collect(reply, sizeof(reply), 1500);
    if (contains(reply, size, "OPENTHREAD"))
        return "openthread";

    tcflush(uart_fd, TCIOFLUSH);
    write_all(ash_rst, sizeof(ash_rst));
    size = collect(reply, sizeof(reply), 1500);
    if (has_rstack(reply, size))
        return "ezsp";

    tcflush(uart_fd, TCIOFLUSH);
    write_all("\r\n", 2);
    size = collect(reply, sizeof(reply), 1000);
    if (contains(reply, size, BOOTLOADER_BANNER))
        return "bootloader";
    return "none";
}

/* ---- bridge ------------------------------------------------------- */

#define MAP_WRITE_SECONDS 2

static struct zigbee_tap tap;

static long monotonic_seconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (long)now.tv_sec;
}

/* Replace the map file atomically.  A failure only costs this update: the
 * map is a convenience and must never stop the bridge. */
static void write_map(const char *path) {
    char temporary[512];
    FILE *out;
    int fd;
    if (snprintf(temporary, sizeof(temporary), "%s.tmp", path) >= (int)sizeof(temporary))
        return;
    /* 0644 whatever the umask: the web server reads it, nothing else may
     * write it (a bridge started from an adb shell inherits umask 0). */
    fd = open(temporary, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0)
        return;
    if (fchmod(fd, 0644) != 0 || !(out = fdopen(fd, "w"))) {
        close(fd);
        unlink(temporary);
        return;
    }
    zt_write(&tap, out);
    if (fclose(out) != 0 || rename(temporary, path) != 0)
        unlink(temporary);
}

/* ---- pairing indicator ------------------------------------------------
 * While ZHA permits joining the ring glows pink; a device that joins flashes
 * it fast.  ledd keeps one pattern under another, so the flash (its own
 * owner, a fixed number of repeats) hands the ring back to the glow when it
 * finishes, or to whatever was there if joining has closed meanwhile.
 * Requests are one-shot and nonblocking: a missing or busy ledd costs a
 * frame of light, never a byte of the relay. */
#define PAIRING_OWNER "zigbee-pairing"
#define JOINED_OWNER "zigbee-joined"

static void led_request(const char *socket_path, const char *request) {
    struct sockaddr_un address;
    int fd;
    size_t length = strlen(request);

    if (!socket_path[0] || strlen(socket_path) >= sizeof(address.sun_path))
        return;
    fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0)
        return;
    memset(&address, 0, sizeof(address));
    address.sun_family = AF_UNIX;
    strcpy(address.sun_path, socket_path);
    /* A local stream socket connects at once or fails (EAGAIN when ledd's
     * backlog is full); there is no in-progress state to wait out. */
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) == 0)
        (void)send(fd, request, length, MSG_DONTWAIT | MSG_NOSIGNAL);
    close(fd);
}

static void led_pattern(const char *socket_path, const char *name, const char *owner,
                        unsigned brightness, unsigned repeats) {
    char request[256];
    if (!strcmp(name, "stop"))
        snprintf(request, sizeof(request),
                 "{\"v\":1,\"id\":1,\"cmd\":\"pattern\",\"args\":"
                 "{\"name\":\"stop\",\"owner\":\"%s\"}}\n", owner);
    else
        snprintf(request, sizeof(request),
                 "{\"v\":1,\"id\":1,\"cmd\":\"pattern\",\"args\":"
                 "{\"name\":\"%s\",\"r\":255,\"g\":40,\"b\":150,"
                 "\"brightness\":%u,\"repeats\":%u,\"owner\":\"%s\"}}\n",
                 name, brightness, repeats, owner);
    led_request(socket_path, request);
}

struct pairing_led {
    const char *socket;
    int shown;               /* the glow is on the ring */
    unsigned long joins;     /* joins already flashed */
};

static void pairing_led_update(struct pairing_led *led, const struct zigbee_tap *t) {
    int open = zt_permit_left(t) != 0;
    if (t->joins != led->joins) {
        led->joins = t->joins;
        led_pattern(led->socket, "flash", JOINED_OWNER, 100, 6);
    }
    if (open != led->shown) {
        led->shown = open;
        if (open)
            led_pattern(led->socket, "pulse", PAIRING_OWNER, 60, 0);
        else
            led_pattern(led->socket, "stop", PAIRING_OWNER, 0, 0);
    }
}

static void bridge(int port) {
    int listener = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    int client = -1;
    int on = 1;
    struct sockaddr_in address;
    unsigned char buffer[1024];
    const char *map = getenv("LIDAR_EFR32_MAP");
    struct pairing_led led = {.socket = getenv("LIDAR_EFR32_LED_SOCKET")};
    long written = 0;

    if (!map)
        map = "/run/libreecho/zigbee-map.json";
    if (!led.socket)
        led.socket = "/run/libreecho/led.sock";
    zt_init(&tap);
    /* A bridge restarted mid-pairing must not leave the glow behind. */
    led_pattern(led.socket, "stop", PAIRING_OWNER, 0, 0);
    tap.now = monotonic_seconds();
    if (map[0])
        write_map(map);
    signal(SIGPIPE, SIG_IGN);
    if (listener < 0)
        die("socket");
    setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on));
    memset(&address, 0, sizeof(address));
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_ANY);
    address.sin_port = htons((uint16_t)port);
    if (bind(listener, (struct sockaddr *)&address, sizeof(address)) < 0)
        die("bind");
    if (listen(listener, 1) < 0)
        die("listen");
    for (;;) {
        struct pollfd fds[3] = {
            {.fd = listener, .events = POLLIN},
            {.fd = uart_fd, .events = POLLIN},
            {.fd = client, .events = POLLIN},  /* -1 is ignored by poll */
        };
        int timeout = tap.dirty && map[0] ? 1000 : -1;
        long left;
        tap.now = monotonic_seconds();
        left = zt_permit_left(&tap);
        if (left > 0 && (timeout < 0 || left * 1000 < timeout))
            timeout = (int)(left * 1000);
        if (poll(fds, 3, timeout) < 0) {
            if (errno == EINTR)
                continue;
            die("poll");
        }
        if (fds[0].revents & POLLIN) {
            int fresh = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
            if (fresh >= 0) {
                if (client >= 0)
                    close(client);
                client = fresh;
                setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on));
            }
        }
        if (fds[1].revents & (POLLIN | POLLERR | POLLHUP)) {
            ssize_t got = read(uart_fd, buffer, sizeof(buffer));
            if (got < 0 && errno != EINTR && errno != EAGAIN)
                die("uart read");
            /* The tap reads a copy after the bytes are in hand; it never
             * writes, so the relay below is unchanged by it. */
            if (got > 0)
                zt_feed(&tap, buffer, (size_t)got, monotonic_seconds());
            /* With no client the bytes are dropped. */
            if (got > 0 && client >= 0) {
                ssize_t sent = 0;
                while (sent < got) {
                    ssize_t n = send(client, buffer + sent, (size_t)(got - sent), MSG_NOSIGNAL);
                    if (n < 0) {
                        if (errno == EINTR)
                            continue;
                        close(client);
                        client = -1;
                        break;
                    }
                    sent += n;
                }
            }
        }
        if (client >= 0 && (fds[2].revents & (POLLIN | POLLERR | POLLHUP))) {
            ssize_t got = recv(client, buffer, sizeof(buffer), 0);
            if (got > 0) {
                write_all(buffer, (size_t)got);
                zt_feed_host(&tap, buffer, (size_t)got, monotonic_seconds());
            } else if (got == 0 || (errno != EINTR && errno != EAGAIN)) {
                close(client);
                client = -1;
            }
        }
        tap.now = monotonic_seconds();
        pairing_led_update(&led, &tap);
        if (map[0] && tap.dirty) {
            long now = monotonic_seconds();
            if (now - written >= MAP_WRITE_SECONDS) {
                tap.now = now;
                tap.dirty = 0;
                written = now;
                write_map(map);
            }
        }
    }
}

static int tap_decode(void) {
    unsigned char buffer[1024];
    size_t got;
    zt_init(&tap);
    while ((got = fread(buffer, 1, sizeof(buffer), stdin)) > 0)
        zt_feed(&tap, buffer, got, 100);
    zt_write(&tap, stdout);
    return 0;
}

/* ---- gbl-check ---------------------------------------------------- */

#define GBL_MIN_SIZE 64
#define GBL_MAX_SIZE (1024 * 1024)
#define GBL_TAG_HEADER 0x03a617ebu
#define GBL_TAG_END 0xfc0404fcu
#define GBL_TAG_ENC_INIT 0xfa0606fau
#define GBL_TAG_ENC_DATA 0xf90707f9u

static uint32_t crc32_ieee(const unsigned char *data, size_t size) {
    uint32_t crc = 0xffffffffu;
    for (size_t i = 0; i < size; i++) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; bit++)
            crc = (crc & 1) ? (crc >> 1) ^ 0xedb88320u : crc >> 1;
    }
    return ~crc;
}

static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

/* Returns NULL when valid, else the reason. */
static const char *gbl_validate(const unsigned char *data, size_t size) {
    size_t offset = 0;
    int first = 1;
    if (size < GBL_MIN_SIZE)
        return "file is smaller than 64 bytes";
    if (size > GBL_MAX_SIZE)
        return "file is larger than 1 MiB";
    while (offset < size) {
        uint32_t tag, length;
        if (size - offset < 8)
            return "truncated tag header";
        tag = le32(data + offset);
        length = le32(data + offset + 4);
        if (first && tag != GBL_TAG_HEADER)
            return "first tag is not HEADER";
        first = 0;
        if (length > size - offset - 8)
            return "tag length runs past the end of the file";
        if (tag == GBL_TAG_ENC_INIT || tag == GBL_TAG_ENC_DATA)
            return "encrypted GBL (the stock bootloader has no key)";
        if (tag == GBL_TAG_END) {
            uint32_t expected;
            if (length != 4)
                return "END tag length is not 4";
            if (offset + 12 != size)
                return "trailing bytes after END";
            expected = le32(data + offset + 8);
            if (crc32_ieee(data, offset + 8) != expected)
                return "END CRC32 mismatch";
            return NULL;
        }
        offset += 8 + length;
    }
    return "no END tag";
}

static int gbl_check(const char *path) {
    FILE *file = fopen(path, "rb");
    unsigned char *data;
    size_t got;
    const char *reason;
    if (!file) {
        fprintf(stderr, "lidar-efr32: gbl-check: %s: %s\n", path, strerror(errno));
        return 1;
    }
    data = malloc(GBL_MAX_SIZE + 1);
    if (!data)
        die("malloc");
    got = fread(data, 1, GBL_MAX_SIZE + 1, file);
    fclose(file);
    reason = gbl_validate(data, got);
    free(data);
    if (reason) {
        fprintf(stderr, "lidar-efr32: gbl-check: %s\n", reason);
        return 1;
    }
    return 0;
}

static void exchange(const unsigned char *frame, size_t size, int seconds) {
    write_all(frame, size);
    for (int waited = 0; waited < seconds * 100; waited++) {
        int byte = read_byte(20);
        if (byte < 0)
            continue;
        printf("%02x", byte);
        fflush(stdout);
    }
    printf("\n");
}

#define USAGE "usage: %s run|flash <file.gbl>|version|probe|bridge <port>|gbl-check <file>|tap-decode\n"

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, USAGE, argv[0]);
        return 2;
    }
    if (strcmp(argv[1], "gbl-check") == 0 && argc == 3)
        return gbl_check(argv[2]);
    if (strcmp(argv[1], "tap-decode") == 0 && argc == 2)
        return tap_decode();
    if (strcmp(argv[1], "bridge") == 0 && argc == 3) {
        char *end = NULL;
        long port = strtol(argv[2], &end, 10);
        if (*argv[2] == '\0' || *end != '\0' || port < 1 || port > 65535) {
            fprintf(stderr, "lidar-efr32: bad port %s\n", argv[2]);
            return 2;
        }
        open_uart();
        bridge((int)port);
        return 1;
    }
    if (strcmp(argv[1], "probe") == 0 && argc == 2) {
        open_uart();
        printf("%s\n", probe_firmware());
        return 0;
    }
    open_uart();
    if (strcmp(argv[1], "run") == 0) {
        open_gpio();
        reset_chip(0);
        hold_lines();
        return 0;
    }
    if (strcmp(argv[1], "version") == 0) {
        /* Spinel PROP_VALUE_GET NCP_VERSION, TID 2.  UART only: the `run`
         * holder owns both control lines for as long as the application
         * should stay out of reset. */
        static const unsigned char frame[] = {0x7e, 0x81, 0x02, 0x02, 0x8e, 0x80, 0x7e};
        exchange(frame, sizeof(frame), 2);
        return 0;
    }
    if (strcmp(argv[1], "flash") == 0 && argc == 3) {
        size_t size = 0;
        unsigned char *data = read_file(argv[2], &size);
        int answered = 0;
        open_gpio();
        for (int probe = 0; probe < BOOTLOADER_PROBES && !answered; probe++) {
            reset_chip(1);
            answered = bootloader_answers();
        }
        if (!answered) {
            fprintf(stderr, "lidar-efr32: the bootloader does not answer\n");
            return 1;
        }
        write_all("1", 1);
        if (xmodem_send(data, size) < 0) {
            fprintf(stderr, "lidar-efr32: upload failed\n");
            return 1;
        }
        free(data);
        reset_chip(0);
        return 0;
    }
    fprintf(stderr, USAGE, argv[0]);
    return 2;
}
