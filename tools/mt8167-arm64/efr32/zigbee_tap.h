/*
 * zigbee_tap.h: passive Zigbee network map for the lidar-efr32 bridge.
 *
 * The bridge relays EZSP-over-ASH bytes between the EFR32 NCP and one TCP
 * client (Home Assistant's ZHA).  The tap reads a copy of the bytes the NCP
 * sends to the host and never writes to either side, so it cannot change or
 * delay the traffic.  It learns the network from callbacks the host already
 * receives:
 *
 *   version response         EZSP protocol and EmberZNet stack version
 *   getEui64 response        the coordinator's IEEE address
 *   incomingMessageHandler   last-hop LQI/RSSI per sender; ZDO Device_annce,
 *                            NWK/IEEE_addr_rsp and Mgmt_Lqi_rsp (neighbour
 *                            tables, read when ZHA scans the topology); ZCL
 *                            Basic manufacturer and model strings
 *   incomingRouteRecordHandler  the relay path from a device to the coordinator
 *   trustCenterJoinHandler   joins, rejoins and leaves
 *   childJoinHandler         the coordinator's own children
 *
 * zt_write() renders the map as JSON.  Node addresses only: names live in
 * Home Assistant, and the owner can label nodes in the LibreEcho UI.
 *
 * Only NCP-to-host frames are decoded.  Frames with a bad CRC, cancelled or
 * substituted frames and anything unrecognised are ignored.
 */
#ifndef ZIGBEE_TAP_H
#define ZIGBEE_TAP_H

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define ZT_MAX_NODES 128
#define ZT_MAX_LINKS 512
#define ZT_MAX_RELAYS 16
#define ZT_TEXT 33
#define ZT_FRAME_MAX 256

enum { ZT_UNKNOWN = 0, ZT_COORDINATOR, ZT_ROUTER, ZT_END_DEVICE };

struct zt_node {
    int used;
    uint16_t nwk;
    unsigned char ieee[8];
    int has_ieee;
    int type;
    int lqi;             /* last-hop LQI of the newest message, -1 unknown */
    int rssi;            /* last-hop RSSI, valid when lqi >= 0 */
    long seen;           /* tap clock of the newest sighting */
    int left;            /* the trust centre reported that it left */
    int relays;          /* -1: no route record yet */
    uint16_t relay[ZT_MAX_RELAYS];
    char manufacturer[ZT_TEXT];
    char model[ZT_TEXT];
};

struct zt_link {         /* a neighbour-table entry: `from` hears `to` */
    int used;
    uint16_t from, to;
    int lqi;
    int relation;        /* ZDO: 0 parent, 1 child, 2 sibling, 3 none */
    long seen;
};

struct zt_ash {           /* ASH receive state for one direction */
    unsigned char frame[ZT_FRAME_MAX];
    size_t length;
    int escape, broken;
};

struct zigbee_tap {
    struct zt_ash ncp;       /* NCP to host */
    struct zt_ash host;      /* host to NCP */
    /* EZSP */
    int protocol;        /* negotiated EZSP version, 0 until seen */
    unsigned stack;      /* EmberZNet version as 0xMmPp nibbles */
    struct zt_node node[ZT_MAX_NODES];
    struct zt_link link[ZT_MAX_LINKS];
    long now;
    int dirty;
    unsigned long frames, ignored;
    /* Permit joining.  The window opens when the NCP accepts the host's
     * permitJoining, or when the host sends a ZDO Mgmt_Permit_Joining_req
     * (ZHA's "add via this device" opens a router only that way).  Zigbee
     * closes it by itself when the duration runs out, so the tap times it. */
    long permit_until;       /* tap clock; 0 closed, -1 open until closed */
    int permit_seq;          /* EZSP sequence of a pending permitJoining, -1 none */
    unsigned permit_duration;
    unsigned long joins;     /* devices that joined (not rejoined) */
};

static void zt_init(struct zigbee_tap *t) {
    memset(t, 0, sizeof(*t));
    t->node[0].used = 1;                    /* the coordinator is always 0x0000 */
    t->node[0].nwk = 0x0000;
    t->node[0].type = ZT_COORDINATOR;
    t->node[0].lqi = -1;
    t->node[0].relays = -1;
    t->permit_seq = -1;
}

/* Seconds of permit joining left: 0 closed, -1 open until closed. */
static long zt_permit_left(const struct zigbee_tap *t) {
    if (t->permit_until < 0)
        return -1;
    return t->permit_until > t->now ? t->permit_until - t->now : 0;
}

static void zt_permit(struct zigbee_tap *t, unsigned duration, int extend) {
    long until = duration == 0 ? 0 : duration == 255 ? -1 : t->now + (long)duration;
    if (extend && until > 0 && (t->permit_until < 0 || t->permit_until > until))
        return;                                      /* never shorten an open window */
    if (t->permit_until != until)
        t->dirty = 1;
    t->permit_until = until;
}

static uint16_t zt_crc(const unsigned char *data, size_t size) {
    uint16_t crc = 0xffff;
    for (size_t i = 0; i < size; i++) {
        crc ^= (uint16_t)(data[i] << 8);
        for (int bit = 0; bit < 8; bit++)
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
    }
    return crc;
}

static uint16_t zt_le16(const unsigned char *p) { return (uint16_t)(p[0] | (p[1] << 8)); }

/* ---- nodes and links ---------------------------------------------- */

static struct zt_node *zt_by_nwk(struct zigbee_tap *t, uint16_t nwk) {
    for (int i = 0; i < ZT_MAX_NODES; i++)
        if (t->node[i].used && t->node[i].nwk == nwk)
            return &t->node[i];
    return NULL;
}

static struct zt_node *zt_by_ieee(struct zigbee_tap *t, const unsigned char *ieee) {
    for (int i = 0; i < ZT_MAX_NODES; i++)
        if (t->node[i].used && t->node[i].has_ieee && memcmp(t->node[i].ieee, ieee, 8) == 0)
            return &t->node[i];
    return NULL;
}

/* Find or add a node.  A full table evicts the longest-unseen device; the
 * coordinator (slot 0) is never evicted. */
static struct zt_node *zt_node(struct zigbee_tap *t, uint16_t nwk, const unsigned char *ieee) {
    struct zt_node *n = ieee ? zt_by_ieee(t, ieee) : NULL;
    if (n && n->nwk != nwk && n != &t->node[0]) {
        struct zt_node *stale = zt_by_nwk(t, nwk);   /* the address was reused */
        if (stale && stale != n && stale != &t->node[0])
            stale->used = 0;
        n->nwk = nwk;                                 /* rejoined with a new address */
    }
    if (!n)
        n = zt_by_nwk(t, nwk);
    if (!n) {
        int slot = -1;
        for (int i = 1; i < ZT_MAX_NODES && slot < 0; i++)
            if (!t->node[i].used)
                slot = i;
        if (slot < 0) {
            slot = 1;
            for (int i = 2; i < ZT_MAX_NODES; i++)
                if (t->node[i].seen < t->node[slot].seen)
                    slot = i;
        }
        n = &t->node[slot];
        memset(n, 0, sizeof(*n));
        n->used = 1;
        n->nwk = nwk;
        n->lqi = -1;
        n->relays = -1;
        n->type = nwk == 0x0000 ? ZT_COORDINATOR : ZT_UNKNOWN;
    }
    if (ieee && !(n == &t->node[0] && n->has_ieee)) {
        memcpy(n->ieee, ieee, 8);
        n->has_ieee = 1;
    }
    t->dirty = 1;
    return n;
}

static void zt_seen(struct zigbee_tap *t, struct zt_node *n) {
    n->seen = t->now;
    n->left = 0;
}

static void zt_drop_links_from(struct zigbee_tap *t, uint16_t from) {
    for (int i = 0; i < ZT_MAX_LINKS; i++)
        if (t->link[i].used && t->link[i].from == from)
            t->link[i].used = 0;
}

static void zt_link(struct zigbee_tap *t, uint16_t from, uint16_t to, int lqi, int relation) {
    int slot = -1, oldest = 0;
    for (int i = 0; i < ZT_MAX_LINKS; i++) {
        if (t->link[i].used && t->link[i].from == from && t->link[i].to == to) {
            slot = i;
            break;
        }
        if (slot < 0 && !t->link[i].used)
            slot = i;
        if (t->link[i].seen < t->link[oldest].seen)
            oldest = i;
    }
    if (slot < 0)
        slot = oldest;
    t->link[slot].used = 1;
    t->link[slot].from = from;
    t->link[slot].to = to;
    t->link[slot].lqi = lqi;
    t->link[slot].relation = relation;
    t->link[slot].seen = t->now;
    t->dirty = 1;
}

/* ---- ZDO and ZCL ---------------------------------------------------- */

static void zt_text(char *out, const unsigned char *in, size_t size) {
    size_t o = 0;
    for (size_t i = 0; i < size && o < ZT_TEXT - 1; i++) {
        unsigned char c = in[i];
        if (c == 0)
            break;
        out[o++] = (c >= 0x20 && c < 0x7f && c != '"' && c != '\\') ? (char)c : '?';
    }
    out[o] = '\0';
}

/* Mgmt_Lqi_rsp: tsn, status, total, start, count, count * 22-byte entries. */
static void zt_lqi_rsp(struct zigbee_tap *t, uint16_t sender, const unsigned char *p, size_t n) {
    if (n < 5 || p[1] != 0)
        return;
    unsigned start = p[3], count = p[4];
    struct zt_node *reporter = zt_node(t, sender, NULL);
    if (reporter->type == ZT_UNKNOWN)
        reporter->type = ZT_ROUTER;                  /* only routers keep neighbour tables */
    if (start == 0)
        zt_drop_links_from(t, sender);               /* a fresh scan replaces the old table */
    for (unsigned i = 0; i < count && 5 + (i + 1) * 22 <= n; i++) {
        const unsigned char *e = p + 5 + i * 22;
        uint16_t nwk = zt_le16(e + 16);
        int kind = e[18] & 0x03, relation = (e[18] >> 4) & 0x07;
        if (relation == 4 || nwk >= 0xfff8)          /* previous child, or not a node */
            continue;
        struct zt_node *neighbour = zt_node(t, nwk, e + 8);
        if (kind == 0)
            neighbour->type = ZT_COORDINATOR;
        else if (kind == 1)
            neighbour->type = ZT_ROUTER;
        else if (kind == 2)
            neighbour->type = ZT_END_DEVICE;
        zt_link(t, sender, nwk, e[21], relation);
    }
}

static void zt_zdo(struct zigbee_tap *t, uint16_t sender, uint16_t cluster,
                   const unsigned char *p, size_t n) {
    if (cluster == 0x0013 && n >= 12) {              /* Device_annce */
        struct zt_node *d = zt_node(t, zt_le16(p + 1), p + 3);
        d->type = (p[11] & 0x02) ? ZT_ROUTER : ZT_END_DEVICE;
        zt_seen(t, d);
    } else if ((cluster == 0x8000 || cluster == 0x8001) && n >= 12 && p[1] == 0) {
        zt_node(t, zt_le16(p + 10), p + 2);          /* NWK_addr_rsp / IEEE_addr_rsp */
    } else if (cluster == 0x8031) {
        zt_lqi_rsp(t, sender, p, n);
    }
}

static int zt_zcl_size(unsigned char type, const unsigned char *p, size_t left) {
    switch (type) {
    case 0x10: case 0x18: case 0x20: case 0x28: case 0x30: case 0x08: return 1;
    case 0x19: case 0x21: case 0x29: case 0x31: case 0x09: return 2;
    case 0x1a: case 0x22: case 0x2a: case 0x0a: return 3;
    case 0x1b: case 0x23: case 0x2b: case 0x0b: case 0x39: return 4;
    case 0x41: case 0x42: return left ? 1 + p[0] : -1;
    default: return -1;
    }
}

/* Basic cluster read-attributes response (0x01) or report (0x0a). */
static void zt_basic(struct zigbee_tap *t, uint16_t sender, const unsigned char *p, size_t n) {
    size_t i = (n && (p[0] & 0x04)) ? 5 : 3;        /* frame control, [manufacturer], tsn, command */
    if (n < i || (p[i - 1] != 0x01 && p[i - 1] != 0x0a) || (p[0] & 0x03) != 0)
        return;
    int report = p[i - 1] == 0x0a;
    while (i + 3 <= n) {
        uint16_t attribute = zt_le16(p + i);
        i += 2;
        if (!report && p[i++] != 0)
            continue;                                /* unsupported attribute: no value */
        if (i >= n)
            return;
        unsigned char type = p[i++];
        int size = zt_zcl_size(type, p + i, n - i);
        if (size < 0 || i + (size_t)size > n)
            return;
        if ((attribute == 0x0004 || attribute == 0x0005) && (type == 0x42 || type == 0x41)) {
            struct zt_node *d = zt_node(t, sender, NULL);
            zt_text(attribute == 0x0004 ? d->manufacturer : d->model, p + i + 1, p[i]);
        }
        i += (size_t)size;
    }
}

/* ---- EZSP callbacks ------------------------------------------------- */

static void zt_incoming(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    /* type, apsFrame(profile, cluster, src ep, dst ep, options, group, seq) */
    if (n < 12)
        return;
    uint16_t profile = zt_le16(p + 1), cluster = zt_le16(p + 3);
    size_t i = 12;
    int lqi, rssi;
    uint16_t sender;
    if (t->protocol >= 14) {                         /* nwk, eui64, binding, address, lqi, rssi, timestamp */
        if (n < i + 19)
            return;
        sender = zt_le16(p + i);
        lqi = p[i + 12];
        rssi = (int8_t)p[i + 13];
        i += 18;
    } else {                                         /* lqi, rssi, sender, binding, address */
        if (n < i + 6)
            return;
        lqi = p[i];
        rssi = (int8_t)p[i + 1];
        sender = zt_le16(p + i + 2);
        i += 6;
    }
    size_t length = p[i++];
    if (i + length > n)
        return;
    static const unsigned char unknown[8];
    const unsigned char *ieee = t->protocol >= 14 ? p + 14 : NULL;
    if (ieee && memcmp(ieee, unknown, 8) == 0)
        ieee = NULL;
    struct zt_node *d = zt_node(t, sender, ieee);
    /* The NCP also hands the host frames it sent itself (ZDO requests to
     * its own address, broadcasts); those report LQI 255 / RSSI 0, which
     * is not a link. */
    if (sender != 0x0000) {
        d->lqi = lqi;
        d->rssi = rssi;
    }
    zt_seen(t, d);
    if (profile == 0x0000)
        zt_zdo(t, sender, cluster, p + i, length);
    else if (cluster == 0x0000)
        zt_basic(t, sender, p + i, length);
}

static void zt_route_record(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    /* source, sourceEui, lastHopLqi, lastHopRssi, relayCount, relays */
    if (n < 13 || 13 + (size_t)p[12] * 2 > n)
        return;
    struct zt_node *d = zt_node(t, zt_le16(p), p + 2);
    unsigned count = p[12];
    d->relays = count > ZT_MAX_RELAYS ? ZT_MAX_RELAYS : (int)count;
    /* Zigbee route records list relays in the order they forwarded the
     * frame: the first entry is the relay nearest the source. */
    for (int r = 0; r < d->relays; r++)
        d->relay[r] = zt_le16(p + 13 + r * 2);
    if (count == 0) {
        d->lqi = p[10];
        d->rssi = (int8_t)p[11];
    }
    zt_seen(t, d);
}

static void zt_trust_center_join(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    /* newNodeId, newNodeEui64, status, policyDecision, parentOfNewNodeId */
    if (n < 14)
        return;
    struct zt_node *d = zt_node(t, zt_le16(p), p + 2);
    if (p[10] == 2) {                                /* EMBER_DEVICE_LEFT */
        d->left = 1;
        d->seen = t->now;
        return;
    }
    /* A new device: an unsecured join (standard or high security) the trust
     * centre did not deny.  Rejoins of known devices are not joins. */
    if ((p[10] == 1 || p[10] == 5) && p[11] != 2) {
        t->joins++;
        d->left = 0;
    }
    zt_seen(t, d);
}

static void zt_child_join(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    /* index, joining, childId, childEui64, childType */
    if (n < 13)
        return;
    struct zt_node *d = zt_node(t, zt_le16(p + 2), p + 4);
    d->type = p[12] == 2 ? ZT_ROUTER : ZT_END_DEVICE;
    if (p[1]) {
        zt_seen(t, d);
        zt_link(t, 0x0000, d->nwk, -1, 1);
    } else {
        for (int i = 0; i < ZT_MAX_LINKS; i++)
            if (t->link[i].used && t->link[i].from == 0x0000 && t->link[i].to == d->nwk)
                t->link[i].used = 0;
    }
}

/* The EZSP frame id and where the parameters start; 0 if too short. */
static int zt_header(const struct zigbee_tap *t, const unsigned char *p, size_t n,
                     unsigned *id, size_t *at) {
    if (n < 3)
        return 0;
    if (p[2] == 0xff) {                              /* EZSP 5-7: seq, fc, 0xff, 0x00, id */
        if (n < 5)
            return 0;
        *id = p[4];
        *at = 5;
    } else if (t->protocol >= 8 || (t->protocol == 0 && p[2] == 0x01)) {
        if (n < 5)                                   /* EZSP 8+: seq, fc (2), id (2) */
            return 0;
        *id = zt_le16(p + 3);
        *at = 5;
    } else {                                         /* EZSP 4: seq, fc, id */
        *id = p[2];
        *at = 3;
    }
    return 1;
}

/* An outgoing ZDO Mgmt_Permit_Joining_req: seq, duration, TC significance. */
static void zt_send_zdo(struct zigbee_tap *t, const unsigned char *aps,
                        const unsigned char *message, size_t n) {
    if (zt_le16(aps) == 0x0000 && zt_le16(aps + 2) == 0x0036 && n >= 2)
        zt_permit(t, message[1], 1);
}

/* One de-randomised EZSP frame from the host. */
static void zt_host_ezsp(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    unsigned id;
    size_t at;
    unsigned char seq;
    if (!zt_header(t, p, n, &id, &at) || (p[1] & 0x80) || (p[2] == 0x00 && t->protocol == 0))
        return;                                      /* a reply, or the version handshake */
    seq = p[0];
    p += at;
    n -= at;
    switch (id) {
    case 0x22:                                       /* permitJoining(duration) */
        if (n >= 1) {
            t->permit_seq = seq;
            t->permit_duration = p[0];
        }
        break;
    case 0x34:          /* sendUnicast: type, destination, apsFrame, tag, length, message */
        if (n >= 16 && n >= 16 + (size_t)p[15])
            zt_send_zdo(t, p + 3, p + 16, p[15]);
        break;
    case 0x36:          /* sendBroadcast: destination, apsFrame, radius, tag, length, message */
        if (n >= 16 && n >= 16 + (size_t)p[15])
            zt_send_zdo(t, p + 2, p + 16, p[15]);
        break;
    default: break;
    }
}

/* One de-randomised EZSP frame from the NCP. */
static void zt_ezsp(struct zigbee_tap *t, const unsigned char *p, size_t n) {
    unsigned id;
    size_t at;
    if (n < 3)
        return;
    if (p[2] == 0x00 && n >= 7 && (p[1] & 0x80)) {   /* legacy version response */
        t->protocol = p[3];
        t->stack = zt_le16(p + 5);
        t->dirty = 1;
        return;
    }
    if (!zt_header(t, p, n, &id, &at))
        return;
    if (!(p[1] & 0x80))
        return;                                      /* not from the NCP */
    if (id == 0x22 && n > at) {                      /* permitJoining reply: status */
        if (t->permit_seq == p[0] && p[at] == 0x00)
            zt_permit(t, t->permit_duration, 0);
        t->permit_seq = -1;
        return;
    }
    p += at;
    n -= at;
    switch (id) {
    case 0x26:                                       /* getEui64 */
        if (n >= 8) {
            memcpy(t->node[0].ieee, p, 8);
            t->node[0].has_ieee = 1;
            t->dirty = 1;
        }
        break;
    case 0x45: zt_incoming(t, p, n); break;
    case 0x59: zt_route_record(t, p, n); break;
    case 0x24: zt_trust_center_join(t, p, n); break;
    case 0x23: zt_child_join(t, p, n); break;
    default: break;
    }
}

static void zt_frame(struct zigbee_tap *t, struct zt_ash *a, int from_ncp) {
    unsigned char *f = a->frame;
    size_t n = a->length;
    if (n < 2 || (n < 4 && f[0] != 0xc1) ||
        zt_crc(f, n - 2) != (uint16_t)((f[n - 2] << 8) | f[n - 1])) {
        if (from_ncp)
            t->ignored++;
        return;
    }
    if (f[0] == 0xc1 && from_ncp) {                  /* RSTACK: the NCP restarted */
        zt_permit(t, 0, 0);
        t->permit_seq = -1;
        return;
    }
    if (f[0] & 0x80)
        return;                                      /* ACK, NAK, RST, ERROR */
    if (from_ncp)
        t->frames++;
    unsigned char random = 0x42;
    for (size_t i = 1; i < n - 2; i++) {
        f[i] ^= random;
        random = (random & 1) ? (unsigned char)((random >> 1) ^ 0xb8) : (unsigned char)(random >> 1);
    }
    if (from_ncp)
        zt_ezsp(t, f + 1, n - 3);
    else
        zt_host_ezsp(t, f + 1, n - 3);
}

static void zt_ash_feed(struct zigbee_tap *t, struct zt_ash *a, int from_ncp,
                        const unsigned char *data, size_t size, long now) {
    t->now = now;
    for (size_t i = 0; i < size; i++) {
        unsigned char c = data[i];
        if (c == 0x7e) {                             /* flag: end of frame */
            if (!a->broken && a->length)
                zt_frame(t, a, from_ncp);
            a->length = 0;
            a->escape = a->broken = 0;
        } else if (c == 0x1a) {                      /* cancel */
            a->length = 0;
            a->escape = a->broken = 0;
        } else if (c == 0x18) {                      /* substitute: frame is bad */
            a->broken = 1;
        } else if (c == 0x11 || c == 0x13) {         /* XON/XOFF */
            continue;
        } else if (c == 0x7d) {
            a->escape = 1;
        } else {
            if (a->escape) {
                c ^= 0x20;
                a->escape = 0;
            }
            if (a->length < ZT_FRAME_MAX)
                a->frame[a->length++] = c;
            else
                a->broken = 1;
        }
    }
}

/* Feed bytes the NCP sent to the host. */
static void zt_feed(struct zigbee_tap *t, const unsigned char *data, size_t size, long now) {
    zt_ash_feed(t, &t->ncp, 1, data, size, now);
}

/* Feed bytes the host sent to the NCP. */
static void zt_feed_host(struct zigbee_tap *t, const unsigned char *data, size_t size, long now) {
    zt_ash_feed(t, &t->host, 0, data, size, now);
}

/* ---- JSON ---------------------------------------------------------- */

static const char *zt_type(int type) {
    switch (type) {
    case ZT_COORDINATOR: return "coordinator";
    case ZT_ROUTER: return "router";
    case ZT_END_DEVICE: return "end_device";
    default: return "unknown";
    }
}

static void zt_write(const struct zigbee_tap *t, FILE *out) {
    int first = 1;
    fprintf(out, "{\"format\":1,\"now\":%ld,\"ezsp\":%d,", t->now, t->protocol);
    if (t->stack)
        fprintf(out, "\"stack\":\"%u.%u.%u.%u\",", (t->stack >> 12) & 15, (t->stack >> 8) & 15,
                (t->stack >> 4) & 15, t->stack & 15);
    fprintf(out, "\"frames\":%lu,\"permit_join\":%ld,\"joins\":%lu,\"nodes\":[",
            t->frames, zt_permit_left(t), t->joins);
    for (int i = 0; i < ZT_MAX_NODES; i++) {
        const struct zt_node *d = &t->node[i];
        if (!d->used)
            continue;
        fprintf(out, "%s{\"nwk\":\"0x%04x\",\"ieee\":", first ? "" : ",", d->nwk);
        first = 0;
        if (d->has_ieee)
            fprintf(out, "\"%02x:%02x:%02x:%02x:%02x:%02x:%02x:%02x\"", d->ieee[7], d->ieee[6],
                    d->ieee[5], d->ieee[4], d->ieee[3], d->ieee[2], d->ieee[1], d->ieee[0]);
        else
            fputs("null", out);
        fprintf(out, ",\"type\":\"%s\",\"seen\":%ld,\"left\":%s", zt_type(d->type), d->seen,
                d->left ? "true" : "false");
        if (d->lqi >= 0)
            fprintf(out, ",\"lqi\":%d,\"rssi\":%d", d->lqi, d->rssi);
        if (d->manufacturer[0])
            fprintf(out, ",\"manufacturer\":\"%s\"", d->manufacturer);
        if (d->model[0])
            fprintf(out, ",\"model\":\"%s\"", d->model);
        if (d->relays >= 0) {
            fputs(",\"route\":[", out);
            for (int r = 0; r < d->relays; r++)
                fprintf(out, "%s\"0x%04x\"", r ? "," : "", d->relay[r]);
            fputc(']', out);
        }
        fputc('}', out);
    }
    fputs("],\"links\":[", out);
    first = 1;
    for (int i = 0; i < ZT_MAX_LINKS; i++) {
        const struct zt_link *l = &t->link[i];
        if (!l->used)
            continue;
        fprintf(out, "%s{\"from\":\"0x%04x\",\"to\":\"0x%04x\",\"relation\":%d,\"seen\":%ld",
                first ? "" : ",", l->from, l->to, l->relation, l->seen);
        if (l->lqi >= 0)
            fprintf(out, ",\"lqi\":%d", l->lqi);
        fputc('}', out);
        first = 0;
    }
    fputs("]}\n", out);
}

#endif
