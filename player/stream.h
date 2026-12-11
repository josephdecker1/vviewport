/* From the bytes of one camera connection to whole H.264 pictures.
 *
 * The connection carries RTP packets, and between them the text answers of the RTSP server (RFC 2326, 10.12). H.264 in
 * RTP is RFC 6184. Nothing here calls the system, so tests/stream_test.c can run it alone.
 * The file that includes this one defines take_buffer() and give_picture().
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

#define PACKET_MAX (4 + 65535)

struct sps { int w, h; bool bt601, full; };      /* size and colors of the pictures. w = 0: not known */

struct stream {
    uint8_t *out;                                /* the picture in the making: */
    int size, used;                              /* room and bytes in it */
    int channel;                                 /* of the video in the connection */
    struct sps sps;
    uint8_t first[512];                          /* parameter sets from the description of the stream, each with a start code */
    int first_len;
    bool answered, key, broken, too_large;       /* key: a decoder can start, or has started */
    uint16_t seq;
    uint32_t time;
    char end[100];                               /* why the stream cannot go on */
};

static bool take_buffer(struct stream *s);       /* sets out and size, and used to 0. false: none is free now, or end is set */
static void give_picture(struct stream *s);      /* out has a whole picture of `used` bytes */

/* ---------------------------------------------------------------- the size and the colors (H.264, 7.3.2.1.1 and E.1.1) */
struct bits { const uint8_t *d; int len, at; };  /* len and at in bits. Reading behind the end gives zeros */

static unsigned bits(struct bits *b, int n)
{
    unsigned v = 0;
    for (; n; n--, b->at++)
        v = v << 1 | (b->at < b->len ? b->d[b->at >> 3] >> (7 - (b->at & 7)) & 1 : 0);
    return v;
}

static unsigned number(struct bits *b)           /* ue(v) */
{
    int zeros = 0;
    while (zeros < 31 && b->at < b->len && !bits(b, 1)) zeros++;
    return (1u << zeros) - 1 + bits(b, zeros);
}

static int delta(struct bits *b)                 /* se(v) */
{
    unsigned v = number(b);
    return v & 1 ? (int)(v / 2) + 1 : -(int)(v / 2);
}

static bool read_sps(const uint8_t *d, int len, struct sps *out)
{
    uint8_t clean[512];
    struct bits b = { clean, 0, 0 };
    int n = 0;
    for (int i = 0; i < len && n < (int)sizeof clean; i++)
        if (i < 2 || d[i] != 3 || d[i - 1] || d[i - 2]) clean[n++] = d[i];   /* 00 00 03 stands for 00 00 */
    b.len = n * 8;

    bits(&b, 8);
    int profile = bits(&b, 8);
    bits(&b, 16);
    number(&b);
    if (memchr("\x64\x6e\x7a\xf4\x2c\x53\x56\x76\x80\x8a\x8b\x86\x87", profile, 13)) {   /* High and above */
        if (number(&b) != 1 || number(&b) || number(&b)) return false;   /* the chip knows only 4:2:0 with 8 bits */
        bits(&b, 1);
        if (bits(&b, 1))
            for (int i = 0; i < 8; i++)
                if (bits(&b, 1))
                    for (int j = 0, last = 8, next = 8; j < (i < 6 ? 16 : 64); j++) {
                        if (next) next = ((unsigned)last + delta(&b)) & 255;
                        if (next) last = next;
                    }
    }
    number(&b);
    unsigned order = number(&b);
    if (order == 0) number(&b);
    if (order == 1) {
        bits(&b, 1); number(&b); number(&b);
        for (unsigned i = number(&b); i && b.at < b.len; i--) number(&b);
    }
    number(&b); bits(&b, 1);
    unsigned w = number(&b) + 1, h = number(&b) + 1, fields = !bits(&b, 1);
    if (w > 120 || h > 120) return false;        /* 1920, the most that the chip takes */
    h *= 1 + fields;
    if (fields) bits(&b, 1);
    bits(&b, 1);
    unsigned crop[4] = { 0 };
    if (bits(&b, 1)) for (int i = 0; i < 4; i++) crop[i] = number(&b);
    if (b.at >= b.len || crop[0] > 960 || crop[1] > 960 || crop[2] > 960 || crop[3] > 960) return false;
    out->w = w * 16 - 2 * (crop[0] + crop[1]);
    out->h = h * 16 - 2 * (1 + fields) * (crop[2] + crop[3]);
    if (out->w < 32 || out->h < 32 || out->h > 1920) return false;

    unsigned matrix = 2;                         /* not said */
    out->full = false;
    if (bits(&b, 1)) {
        if (bits(&b, 1) && bits(&b, 8) == 255) { bits(&b, 16); bits(&b, 16); }   /* shape of a pixel */
        if (bits(&b, 1)) bits(&b, 1);
        if (bits(&b, 1)) {
            bits(&b, 3);
            out->full = bits(&b, 1);
            if (bits(&b, 1)) { bits(&b, 16); matrix = bits(&b, 8); }
        }
    }
    out->bt601 = matrix == 2 ? out->h <= 576 : matrix >= 4 && matrix <= 6;
    return true;
}

/* ---------------------------------------------------------------- pictures */
static void add(struct stream *s, const void *d, int len)
{
    if (len > s->size - s->used) { s->too_large = true; return; }
    memcpy(s->out + s->used, d, len);
    s->used += len;
}

static void finish(struct stream *s)
{
    if (!s->used) return;
    if (!s->too_large) { give_picture(s); s->out = NULL; }
    s->used = 0;
    s->too_large = false;
}

/* The start of a unit, or all of it. false: nobody needs it. */
static bool begin(struct stream *s, const uint8_t *d, int len)
{
    int type = d[0] & 31;
    if (type == 7) {
        struct sps now = { 0 };
        if (!read_sps(d, len, &now)) return false;
        if (s->key && (now.w != s->sps.w || now.h != s->sps.h || now.bt601 != s->sps.bt601 || now.full != s->sps.full)) {
            snprintf(s->end, sizeof s->end, "the camera changed its picture to %dx%d", now.w, now.h);
            return false;
        }
        s->sps = now;
    }
    if (!s->key) {                               /* before the first whole picture there is only a grey smear to see */
        if ((type != 7 && type != 5) || !s->sps.w || !take_buffer(s)) return false;
        s->key = true;
        add(s, s->first, s->first_len);
    }
    add(s, "\0\0\0\1", 4);
    add(s, d, len);
    return true;
}

static void payload(struct stream *s, const uint8_t *d, int len)
{
    int type = d[0] & 31;
    if (type == 28 && len > 2) {                 /* a piece of a unit */
        uint8_t head = (d[0] & 0xE0) | (d[1] & 31);
        if (d[1] & 0x80) s->broken = !begin(s, &head, 1);
        if (!s->broken) add(s, d + 2, len - 2);
    } else if (type == 24) {                     /* several units */
        for (int at = 1, n; at + 2 < len && !s->end[0]; at += n) {
            n = d[at] << 8 | d[at + 1];
            at += 2;
            if (!n || n > len - at) break;
            begin(s, d + at, n);
        }
    } else if (type > 0 && type < 24)
        begin(s, d, len);
}

static bool packet(struct stream *s, const uint8_t *d, int len)   /* false: no free buffer, come back with the same packet */
{
    if (len < 12 || d[0] >> 6 != 2) return true;
    int head = 12 + 4 * (d[0] & 15);
    if (d[0] & 0x10) {
        if (len < head + 4) return true;
        head += 4 + 4 * (d[head + 2] << 8 | d[head + 3]);
    }
    int size = len - head - (d[0] & 0x20 ? d[len - 1] : 0);
    uint16_t seq = d[2] << 8 | d[3];
    uint32_t time = (uint32_t)d[4] << 24 | d[5] << 16 | d[6] << 8 | d[7];

    if (time != s->time) finish(s);              /* the server did not mark the end of the last picture */
    if (s->key && !s->out && !take_buffer(s)) return false;
    if (seq != (uint16_t)(s->seq + 1)) s->broken = true;   /* the server left something out */
    s->seq = seq;
    s->time = time;
    if (size > 0) payload(s, d + head, size);
    if (d[1] & 0x80) finish(s);
    return true;
}

/* ---------------------------------------------------------------- the connection */
static int answer(struct stream *s, const uint8_t *d, int len)   /* its length, or 0 when its end is not here */
{
    char text[2049];
    int n = len < 2048 ? len : 2048;
    memcpy(text, d, n);
    text[n] = 0;
    char *stop = strstr(text, "\r\n\r\n");
    if (!stop) {
        if (n == 2048 || (int)strlen(text) < n) snprintf(s->end, sizeof s->end, "the server sent something that is not RTSP");
        return 0;
    }
    stop[2] = 0;
    long body = 0;
    for (char *line = text; (line = strstr(line, "\r\n")) && *(line += 2);)
        if (!strncasecmp(line, "content-length:", 15)) body = atol(line + 15);
    if (body < 0 || body > 32768) { snprintf(s->end, sizeof s->end, "the server sent a text of %ld bytes", body); return 0; }
    if (!s->answered && strncmp(text, "RTSP/1.0 200", 12)) {   /* the answer to PLAY. The ones after it do not matter */
        snprintf(s->end, sizeof s->end, "the server refused: %.*s", (int)strcspn(text, "\r\n"), text);
        return 0;
    }
    s->answered = true;
    return stop + 4 - text + body;
}

/* Takes what it can, and returns how many bytes that was. The rest is not complete, or waits for a free buffer. */
static int feed(struct stream *s, const uint8_t *d, int len)
{
    int at = 0;
    while (len - at >= 4 && !s->end[0]) {
        const uint8_t *p = d + at;
        int size = p[0] == '$' ? 4 + (p[2] << 8 | p[3]) : answer(s, p, len - at);
        if (!size || len - at < size) break;
        if (p[0] == '$' && p[1] == s->channel && !packet(s, p + 4, size - 4)) break;
        at += size;
    }
    return at;
}

/* Leaves out everything until the next key picture. Only while the stream waits for a free buffer, so out is NULL. */
static void skip(struct stream *s)
{
    s->key = false;
    s->broken = true;                            /* the rest of a unit that has begun */
}

static void start(struct stream *s, int channel, const void *sets, int len)
{
    *s = (struct stream){ .channel = channel, .broken = true };
    if (len < 4 || len > (int)sizeof s->first) return;
    memcpy(s->first, sets, s->first_len = len);
    for (int at = 4, next; at < len; at = next + 4) {
        for (next = at; next < len && (next + 4 > len || memcmp(s->first + next, "\0\0\0\1", 4)); next++);
        if (next > at && (s->first[at] & 31) == 7 && !read_sps(s->first + at, next - at, &s->sps)) s->sps.w = 0;
    }
}
