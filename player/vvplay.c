/* vvplay: shows H.264 cameras on the screen of a Raspberry Pi, with as little processor time as possible.
 *
 * One thread does everything. The decoder chip writes each picture into memory that the display chip reads, so no
 * picture is ever copied. Every tile has two layers of the display: its video, and its name above it.
 *
 * The program wakes up once for each refresh of the screen. Then it reads all cameras, gives the decoder the pictures
 * whose time has come, and puts the newest picture of every tile on the screen in one step. It does not wake up for each
 * network packet: on a small board the waking up costs more than the work.
 *
 * Each picture waits until HOLD seconds after the camera made it. Wi-Fi stands still now and then, and then brings several
 * pictures at once. On a Pi Zero W that was mostly 0.1 to 0.24 seconds, several times in 10 seconds, once 0.37 seconds
 * (2026-12-11). Without the wait every tile stops for that long and then jumps. A longer stall still shows, less the wait.
 *
 * piscreen.py starts it, with one end of a Unix socket as standard input. Each message is one line, and may have data
 * after the line:
 *   play <tile> <stream> <x> <y> <w> <h> <channel>   with the connection to the camera, and its parameter sets as data
 *   stop <tile>                                      black, the name stays
 *   label <tile> <x> <y> <w> <h>                     the name as a picture, one bit for each pixel. No data: no name
 *   close <tile>                                     forget the tile
 * It answers:
 *   screen <w> <h> <tiles> <hz>                      first of all, with the number of tiles that it can show
 *   shown <tile> <stream>                            the first picture is on the screen, also after a refusal
 *   refused <tile> <stream> <why>                    the display does not take the pictures of this tile now
 *   slow <tile> <stream>                             the decoder is too slow, so the tile leaves pictures out to stay live
 *   ended <tile> <stream> <why>                      the tile is black, and the connection is closed
 * It ends when the other side of the socket is closed.
 *
 * vvplay [seconds without a picture until a stream counts as dead]
 */
#define _GNU_SOURCE
#include <drm/drm.h>
#include <drm/drm_fourcc.h>
#include <drm/drm_mode.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#include "stream.h"

#define TILES 16
#define INPUTS 3                                 /* H.264 pictures on their way to the decoder, for each camera */
#define INSIDE 24                                /* pictures in the decoder. H.264 lets it hold back 16, and some are on their way */
#define OUTPUTS 5                                /* on the screen, on its way there, and three for the decoder */
#define READ (16 << 10)                          /* as much at a time as the first cache of the processor holds */
#define RETRY 10                                 /* seconds until the display gets a tile again that it refused */
#define LATE 1.0                                 /* seconds that a tile may be behind its camera */
#define HOLD 0.3                                 /* seconds that each picture waits after the camera made it */
#define HELD 128                                 /* pictures that may wait, for each camera */
#define RISE 0.001                               /* seconds a second: more than two clocks drift apart */
#define PICTURE_MAX (768 << 10)                  /* the largest buffer that the decoder has */
#define TICK 16                                  /* milliseconds */
#define P(x) ((uintptr_t)(x))
#define IN V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE     /* V4L2 calls the input of the decoder "output" */
#define OUT V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE

enum { FB, CRTC, SRC_X, SRC_Y, SRC_W, SRC_H, X, Y, W, H, ENCODING, RANGE, TYPE, ZPOS, PROPS };
static const char *const prop_names[PROPS] = { "FB_ID", "CRTC_ID", "SRC_X", "SRC_Y", "SRC_W", "SRC_H", "CRTC_X", "CRTC_Y",
                                               "CRTC_W", "CRTC_H", "COLOR_ENCODING", "COLOR_RANGE", "type", "zpos" };
struct plane { uint32_t id, prop[PROPS]; uint64_t type, zpos; };

struct tile {
    struct stream s;                             /* first, so that a pointer to it is a pointer to the tile */
    bool used;
    int id, play;                                /* the numbers that Python gave to the tile and to the stream */
    struct plane *video, *label;
    uint32_t label_fb;
    int x, y, w, h;
    int sock;                                    /* -1: nothing plays */
    uint8_t *rest;                               /* what came in but is not used yet */
    int have;
    int dev;                                     /* the decoder, -1: not open */
    uint8_t *in[INPUTS];
    size_t in_size;
    unsigned in_free;                            /* one bit for each */
    int in_now, outs;
    int inside;                                  /* pictures that went into the decoder and did not come out */
    unsigned room;                               /* so many may be inside at a time */
    unsigned given, done;                        /* the number of the last picture that went in, and of the last one that came out */
    uint32_t fb[VIDEO_MAX_FRAME];
    int next, sent, shown;                       /* decoded, on its way to the screen, on the screen. -1: none */
    bool placed, refused;
    unsigned pictures;
    double last, retry;
    uint8_t *making;                             /* the picture that comes in now */
    struct held { uint8_t *data; int len; double when; } held[HELD];   /* pictures that wait for their time */
    int first, waiting;
    bool timed;                                  /* the camera's clock is known: */
    uint32_t ref;                                /* at this time stamp of the camera */
    double offset, offset_at;                    /* the clock of this program showed this, less the delay of the network */
    double credit;                               /* seconds that this program stood still, so the decoder was not too slow */
    bool slow;
    bool reorders;                               /* its camera sent B pictures, so its parameter sets stay as they are */
};

static struct tile tiles[TILES];
static struct plane planes[TILES * 2];
static int card, pairs;
static uint32_t crtc, screen_w, screen_h, screen_hz;
static char decoder[32];
static uint32_t format;                          /* of the pictures, the same for the decoder and the display */
static double now, stall = 15;
static bool flipping;                            /* the display still works on the last change */

static void tell(const char *f, ...)
{
    char line[256];
    va_list a;
    va_start(a, f);
    int n = vsnprintf(line, sizeof line, f, a);
    va_end(a);
    send(0, line, n < (int)sizeof line ? n : (int)sizeof line - 1, MSG_NOSIGNAL);
}

static void die(const char *f, ...)
{
    va_list a;
    va_start(a, f);
    fprintf(stderr, "vvplay: ");
    vfprintf(stderr, f, a);
    fprintf(stderr, "\n");
    va_end(a);
    exit(1);
}

static int call(int fd, unsigned long what, void *arg)
{
    int r;
    while ((r = ioctl(fd, what, arg)) < 0 && errno == EINTR);
    return r;
}

/* ---------------------------------------------------------------- changes of the screen */
static struct { uint32_t obj[TILES * 4], count[TILES * 4], prop[TILES * 4 * PROPS]; uint64_t value[TILES * 4 * PROPS]; int objs, props; } change;
static uint32_t old[TILES * OUTPUTS];            /* pictures that this change takes off the screen */
static int olds;

static int commit(uint32_t flags)                /* without DRM_MODE_ATOMIC_NONBLOCK it returns when the change is on the screen */
{
    struct drm_mode_atomic a = { .flags = flags, .count_objs = change.objs, .objs_ptr = P(change.obj), .count_props_ptr = P(change.count),
                                 .props_ptr = P(change.prop), .prop_values_ptr = P(change.value) };
    change.objs = change.props = 0;
    return call(card, DRM_IOCTL_MODE_ATOMIC, &a);
}

/* Names that change and tiles that turn black. Each wait for the screen takes a refresh, so all of them go in one step. */
static void settle(void)
{
    if (change.objs && commit(0)) fprintf(stderr, "vvplay: the display refused a change: %s\n", strerror(errno));
    while (olds) call(card, DRM_IOCTL_MODE_RMFB, &old[--olds]);   /* it would also take them off the screen, but slowly */
}

static void object(uint32_t id)
{
    if (change.objs >= TILES * 3) settle();
    change.obj[change.objs] = id;
    change.count[change.objs++] = 0;
}

static void set(uint32_t prop, uint64_t value)
{
    if (!prop) return;                           /* this display does not have it */
    change.prop[change.props] = prop;
    change.value[change.props++] = value;
    change.count[change.objs - 1]++;
}

static void layer(const struct plane *p, uint32_t fb, int src_w, int src_h, int x, int y, int w, int h)
{
    object(p->id);
    set(p->prop[FB], fb);
    set(p->prop[CRTC], crtc);
    set(p->prop[SRC_X], 0);
    set(p->prop[SRC_Y], 0);
    set(p->prop[SRC_W], (uint64_t)src_w << 16);
    set(p->prop[SRC_H], (uint64_t)src_h << 16);
    set(p->prop[X], x);
    set(p->prop[Y], y);
    set(p->prop[W], w);
    set(p->prop[H], h);
}

static void layer_off(const struct plane *p)
{
    object(p->id);
    set(p->prop[FB], 0);
    set(p->prop[CRTC], 0);
}

static void forget_fb(uint32_t *fb)
{
    if (olds == sizeof old / sizeof *old) settle();
    if (*fb) old[olds++] = *fb;
    *fb = 0;
}

/* ---------------------------------------------------------------- decoder */
static struct v4l2_buffer buffer(int type, struct v4l2_plane *plane, int index, int used)
{
    *plane = (struct v4l2_plane){ .bytesused = used };
    return (struct v4l2_buffer){ .type = type, .index = index, .memory = V4L2_MEMORY_MMAP, .field = V4L2_FIELD_NONE, .m.planes = plane, .length = 1 };
}

static int queue(struct tile *t, int type, int index, int used)
{
    struct v4l2_plane p;
    struct v4l2_buffer b = buffer(type, &p, index, used);
    b.timestamp.tv_sec = t->given;               /* the driver gives it to the picture that comes out */
    return call(t->dev, VIDIOC_QBUF, &b);
}

static int dequeue(struct tile *t, int type)     /* the index of a buffer that the decoder is done with, or -1 */
{
    struct v4l2_plane p;
    struct v4l2_buffer b = buffer(type, &p, 0, 0);
    if (call(t->dev, VIDIOC_DQBUF, &b)) return -1;
    unsigned number = b.timestamp.tv_sec;
    if (type == OUT) t->done = number > t->done && number <= t->given ? number : t->done + (t->done < t->given);
    return b.index;
}

static void give_back(struct tile *t, int *index)
{
    if (*index >= 0) queue(t, OUT, *index, 0);
    *index = -1;
}

static void hide(struct tile *t)                 /* an old picture must not look like live video */
{
    if (t->placed) layer_off(t->video);
    t->placed = false;
}

static bool outputs_on(struct tile *t)           /* the pictures: from the decoder to the display */
{
    struct v4l2_format f = { .type = OUT };
    struct v4l2_requestbuffers r = { .count = OUTPUTS, .type = OUT, .memory = V4L2_MEMORY_MMAP };
    if (call(t->dev, VIDIOC_G_FMT, &f)) return false;
    f.fmt.pix_mp.pixelformat = format;
    f.fmt.pix_mp.width = t->s.sps.w;
    f.fmt.pix_mp.height = t->s.sps.h;
    if (call(t->dev, VIDIOC_S_FMT, &f) || f.fmt.pix_mp.pixelformat != format || call(t->dev, VIDIOC_REQBUFS, &r)) return false;
    uint32_t pitch = f.fmt.pix_mp.plane_fmt[0].bytesperline, luma = pitch * f.fmt.pix_mp.height;
    t->outs = r.count;
    for (int i = 0; i < t->outs; i++) {
        struct v4l2_exportbuffer e = { .type = OUT, .index = i, .flags = O_CLOEXEC };
        struct drm_prime_handle h = { 0 };
        if (call(t->dev, VIDIOC_EXPBUF, &e)) return false;
        h.fd = e.fd;
        int failed = call(card, DRM_IOCTL_PRIME_FD_TO_HANDLE, &h);
        close(e.fd);
        if (failed) return false;
        struct drm_mode_fb_cmd2 fb = { .width = t->s.sps.w, .height = t->s.sps.h, .pixel_format = format };
        for (int k = 0; k < (format == DRM_FORMAT_NV12 ? 2 : 3); k++) {
            fb.handles[k] = h.handle;
            fb.pitches[k] = k && format != DRM_FORMAT_NV12 ? pitch / 2 : pitch;
            fb.offsets[k] = k == 2 ? luma * 5 / 4 : k ? luma : 0;
        }
        failed = call(card, DRM_IOCTL_MODE_ADDFB2, &fb);
        call(card, DRM_IOCTL_GEM_CLOSE, &(struct drm_gem_close){ .handle = h.handle });   /* the picture has its own hold on it */
        if (failed) return false;
        t->fb[i] = fb.fb_id;
        if (queue(t, OUT, i, 0)) return false;
    }
    return !call(t->dev, VIDIOC_STREAMON, &(int){ OUT });
}

static void outputs_off(struct tile *t)
{
    hide(t);
    t->next = t->sent = t->shown = -1;
    for (int i = 0; i < t->outs; i++) forget_fb(&t->fb[i]);
    t->outs = 0;
}

static bool inputs_on(struct tile *t)
{
    struct v4l2_format f = { .type = IN };
    struct v4l2_requestbuffers r = { .count = INPUTS, .type = IN, .memory = V4L2_MEMORY_MMAP };
    f.fmt.pix_mp = (struct v4l2_pix_format_mplane){ .width = t->s.sps.w, .height = t->s.sps.h, .pixelformat = V4L2_PIX_FMT_H264, .num_planes = 1 };
    if (call(t->dev, VIDIOC_S_FMT, &f) || call(t->dev, VIDIOC_REQBUFS, &r)) return false;
    for (unsigned i = 0; i < r.count && i < INPUTS; i++) {
        struct v4l2_plane p;
        struct v4l2_buffer b = buffer(IN, &p, i, 0);
        if (call(t->dev, VIDIOC_QUERYBUF, &b)) return false;
        t->in_size = p.length;
        void *at = mmap(0, p.length, PROT_READ | PROT_WRITE, MAP_SHARED, t->dev, p.m.mem_offset);
        if (at == MAP_FAILED) return false;
        t->in[i] = at;
        t->in_free |= 1u << i;
    }
    call(t->dev, VIDIOC_SUBSCRIBE_EVENT, &(struct v4l2_event_subscription){ .type = V4L2_EVENT_SOURCE_CHANGE });
    return !call(t->dev, VIDIOC_STREAMON, &(int){ IN });
}

static bool take_buffer(struct stream *s)        /* for the picture that comes in */
{
    struct tile *t = (struct tile *)s;
    if (t->waiting == HELD) return false;
    s->out = t->making;
    s->size = PICTURE_MAX;
    s->used = 0;
    return true;
}

static void give_picture(struct stream *s)       /* it waits for its time, see release() */
{
    struct tile *t = (struct tile *)s;
    double rel = (int32_t)(s->time - t->ref) / 90e3;
    if (!t->timed) { t->timed = true; t->ref = s->time; t->offset = t->offset_at = now; rel = 0; }
    if (rel > 3600 || rel < -3600) { t->offset += rel; t->ref = s->time; rel = 0; }   /* the count would run over */
    t->offset += (now - t->offset_at) * RISE;
    t->offset_at = now;
    if (now - rel < t->offset || now - rel > t->offset + 10) t->offset = now - rel;   /* the fastest network so far, or the camera's clock jumped */
    struct held *h = &t->held[(t->first + t->waiting) % HELD];
    if (!(h->data = malloc(s->used))) { snprintf(s->end, sizeof s->end, "no memory left"); return; }
    memcpy(h->data, s->out, h->len = s->used);
    h->when = t->offset + rel + HOLD > now ? t->offset + rel + HOLD : now;   /* a camera that counts too slowly does not make it older */
    t->waiting++;
}

static bool decoder_takes(struct tile *t)        /* a free buffer of the decoder in in_now. false: none now, or end is set */
{
    if (t->given - t->done >= t->room) {         /* more would only get old inside the decoder, where nobody sees it */
        if (now - t->last < LATE) return false;
        t->room++;                               /* nothing comes out: this decoder needs more before it starts */
    }
    if (t->dev < 0) {
        t->dev = open(decoder, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (t->dev < 0 || !inputs_on(t) || !outputs_on(t)) {
            snprintf(t->s.end, sizeof t->s.end, "the decoder does not start for %dx%d: %s (is gpu_mem too small?)", t->s.sps.w, t->s.sps.h, strerror(errno));
            return false;
        }
    }
    for (int i; !t->in_free && (i = dequeue(t, IN)) >= 0;) t->in_free |= 1u << i;
    if (!t->in_free) return false;
    t->in_now = __builtin_ctz(t->in_free);
    t->in_free &= t->in_free - 1;
    return true;
}

/* The decoder gets each picture when its time has come. So the pictures keep the pace of the camera, also when the network
 * stood still for a moment and then brought several at once. */
static void release(struct tile *t)
{
    while (t->waiting && t->held[t->first].when <= now && !t->s.end[0] && decoder_takes(t)) {
        struct held *h = &t->held[t->first];
        if (h->len <= (int)t->in_size) {
            memcpy(t->in[t->in_now], h->data, h->len);
            t->given++;
            if (queue(t, IN, t->in_now, h->len)) snprintf(t->s.end, sizeof t->s.end, "the decoder takes no more data: %s", strerror(errno));
            t->inside++;
        } else
            t->in_free |= 1u << t->in_now;       /* larger than the decoder takes */
        free(h->data);
        t->first = (t->first + 1) % HELD;
        t->waiting--;
    }
}

static void forget(struct tile *t)               /* all pictures that wait, and the one that comes in */
{
    for (; t->waiting; t->waiting--, t->first = (t->first + 1) % HELD) free(t->held[t->first].data);
    t->s.out = NULL;
    t->s.used = 0;
    t->s.too_large = false;
    skip(&t->s);
}

static void take_pictures(struct tile *t)
{
    while (t->inside > 0) {
        int i = dequeue(t, OUT);
        if (i >= 0) {
            give_back(t, &t->next);              /* never shown, a newer one is here */
            t->next = i;
            t->inside--;
            t->pictures++;
            t->last = now;
        } else if (errno == EPIPE) {             /* the decoder found something different from what we asked for */
            struct v4l2_event e;
            while (!call(t->dev, VIDIOC_DQEVENT, &e));
            outputs_off(t);
            settle();                            /* gives the memory back first */
            if (call(t->dev, VIDIOC_STREAMOFF, &(int){ OUT }) ||
                call(t->dev, VIDIOC_REQBUFS, &(struct v4l2_requestbuffers){ .type = OUT, .memory = V4L2_MEMORY_MMAP }) || !outputs_on(t))
                snprintf(t->s.end, sizeof t->s.end, "the decoder does not start again: %s", strerror(errno));
            return;
        } else {
            if (errno != EAGAIN) snprintf(t->s.end, sizeof t->s.end, "the decoder stopped: %s", strerror(errno));
            return;
        }
    }
}

/* ---------------------------------------------------------------- tiles */
static void stop(struct tile *t)
{
    if (t->sock < 0) return;
    outputs_off(t);
    for (int i = 0; i < INPUTS; i++) if (t->in[i]) munmap(t->in[i], t->in_size);
    memset(t->in, 0, sizeof t->in);
    t->in_free = t->inside = t->have = 0;
    if (t->dev >= 0) close(t->dev);
    close(t->sock);
    forget(t);
    free(t->rest);
    free(t->making);
    t->rest = t->making = NULL;
    t->dev = t->sock = -1;
}

static void end(struct tile *t, const char *why)
{
    stop(t);
    tell("ended %d %d %s", t->id, t->play, why);
}

/* Old pictures must not look like live video. When the decoder is slower than the camera, the pictures wait longer and
 * longer for it. When the oldest one is a second late, the tile leaves out all that wait and goes on with the next key
 * picture. Before the first picture came out, the decoder only fills up. */
static void stay_live(struct tile *t)
{
    if (!t->waiting || t->held[t->first].when > now) { t->credit = 0; return; }   /* nothing is late, a pause is over too */
    if (!t->pictures || now - t->held[t->first].when - t->credit <= LATE) return;
    forget(t);
    if (!t->slow) tell("slow %d %d", t->id, t->play);
    t->slow = true;
}

static void read_camera(struct tile *t)
{
    static uint8_t buf[PACKET_MAX + READ];       /* for all tiles, so that it stays in the cache */
    bool more = true;
    while (more && !t->s.end[0] && !(t->s.key && !t->s.out && !take_buffer(&t->s))) {   /* none free: the data waits in the network */
        int room = sizeof buf - t->have < READ ? sizeof buf - t->have : READ, got = 0;
        memcpy(buf, t->rest, t->have);
        if (room && (got = read(t->sock, buf + t->have, room)) <= 0) {
            if (!got || (errno != EAGAIN && errno != EINTR)) {
                end(t, got ? strerror(errno) : "the server closed the connection");
                return;
            }
            got = 0;
        }
        more = got == READ;
        got += t->have;
        int used = feed(&t->s, buf, got);
        memcpy(t->rest, buf + used, t->have = got - used);
    }
}

static void refuse(struct tile *t, const char *why)
{
    hide(t);
    settle();
    give_back(t, &t->next);
    give_back(t, &t->sent);
    give_back(t, &t->shown);
    t->retry = now + RETRY;
    if (!t->refused) tell("refused %d %d a picture of %dx%d: %s", t->id, t->play, t->s.sps.w, t->s.sps.h, why);
    t->refused = true;
}

static void put(const struct tile *t)            /* the next picture, as large as possible in the middle of the tile */
{
    if (t->placed) {
        object(t->video->id);
        set(t->video->prop[FB], t->fb[t->next]);
        return;
    }
    const struct sps *p = &t->s.sps;
    int w = t->w, h = (t->w * p->h + p->w / 2) / p->w;
    if (h > t->h) { h = t->h; w = (t->h * p->w + p->h / 2) / p->h; }
    layer(t->video, t->fb[t->next], p->w, p->h, t->x + (t->w - w) / 2, t->y + (t->h - h) / 2, w, h);
    set(t->video->prop[ENCODING], !p->bt601);    /* DRM_COLOR_YCBCR_BT601 is 0, DRM_COLOR_YCBCR_BT709 is 1 */
    set(t->video->prop[RANGE], p->full);
}

static void flip(void)                           /* the newest picture of every tile, in one step */
{
    const uint32_t go = DRM_MODE_ATOMIC_NONBLOCK | DRM_MODE_PAGE_FLIP_EVENT;
    struct tile *with[TILES];
    int n = 0;
    for (struct tile *t = tiles; t < tiles + TILES; t++)
        if (t->sock >= 0 && t->next >= 0 && now >= t->retry) { with[n++] = t; put(t); }
    if (!n) return;
    if (commit(go)) {
        if (errno == EBUSY) return;              /* next time */
        int good = 0;                            /* find the ones that the display refuses */
        for (int i = 0; i < n; i++) {
            for (int k = 0; k < good; k++) put(with[k]);
            put(with[i]);
            if (!commit(DRM_MODE_ATOMIC_TEST_ONLY)) with[good++] = with[i];
            else if (errno != EBUSY) refuse(with[i], strerror(errno));
        }
        for (int k = 0; k < good; k++) put(with[k]);
        if (!(n = good) || commit(go)) { change.objs = change.props = 0; return; }
    }
    flipping = true;
    for (int i = 0; i < n; i++) {
        struct tile *t = with[i];
        if (!t->placed) tell("shown %d %d", t->id, t->play);
        t->placed = true;
        t->refused = false;
        t->sent = t->next;
        t->next = -1;
    }
}

static void flipped(void)
{
    char events[512];
    if (read(card, events, sizeof events) <= 0) return;
    flipping = false;
    for (struct tile *t = tiles; t < tiles + TILES; t++)
        if (t->sent >= 0) {
            give_back(t, &t->shown);
            t->shown = t->sent;
            t->sent = -1;
        }
}

/* ---------------------------------------------------------------- messages of piscreen.py */
static void label(struct tile *t, int x, int y, int w, int h, const uint8_t *bits, int len)
{
    uint32_t row = (w + 7) / 8;
    forget_fb(&t->label_fb);
    if (w > 0 && h > 0 && len >= (int)row * h) {
        struct drm_mode_create_dumb d = { .width = w, .height = h, .bpp = 16 };
        struct drm_mode_map_dumb m = { 0 };
        if (call(card, DRM_IOCTL_MODE_CREATE_DUMB, &d)) return;
        m.handle = d.handle;
        uint8_t *at = call(card, DRM_IOCTL_MODE_MAP_DUMB, &m) ? MAP_FAILED : mmap(0, d.size, PROT_READ | PROT_WRITE, MAP_SHARED, card, m.offset);
        if (at != MAP_FAILED) {
            for (int i = 0; i < h; i++)
                for (int k = 0; k < w; k++) ((uint16_t *)(at + i * d.pitch))[k] = bits[i * row + k / 8] >> (7 - k % 8) & 1 ? 0xFFFF : 0;
            munmap(at, d.size);
            struct drm_mode_fb_cmd2 fb = { .width = w, .height = h, .pixel_format = DRM_FORMAT_RGB565, .handles = { d.handle }, .pitches = { d.pitch } };
            if (!call(card, DRM_IOCTL_MODE_ADDFB2, &fb)) t->label_fb = fb.fb_id;
        }
        call(card, DRM_IOCTL_MODE_DESTROY_DUMB, &(struct drm_mode_destroy_dumb){ .handle = d.handle });
    }
    if (t->label_fb) layer(t->label, t->label_fb, w, h, x, y, w, h);
    else layer_off(t->label);
}

static struct tile *find(int id, bool make)      /* NULL: not there, or the display has no layers left for a new one */
{
    struct tile *none = NULL;
    for (int i = pairs - 1; i >= 0; i--) {
        if (tiles[i].used && tiles[i].id == id) return &tiles[i];
        if (!tiles[i].used) none = &tiles[i];
    }
    if (!make || !none) return NULL;
    none->used = true;
    none->id = id;
    return none;
}

static bool message(void)                        /* false: there is none */
{
    static char text[16 << 10];
    union { struct cmsghdr head; char room[CMSG_SPACE(sizeof(int))]; } control;
    struct iovec io = { text, sizeof text - 1 };
    struct msghdr m = { .msg_iov = &io, .msg_iovlen = 1, .msg_control = &control, .msg_controllen = sizeof control };
    int len = recvmsg(0, &m, MSG_DONTWAIT | MSG_CMSG_CLOEXEC), sock = -1, id, play, x, y, w, h, channel;
    if (len < 0 && (errno == EAGAIN || errno == EINTR)) return false;
    if (len <= 0) exit(0);                       /* the kernel takes all pictures off the screen */
    if (CMSG_FIRSTHDR(&m)) memcpy(&sock, CMSG_DATA(CMSG_FIRSTHDR(&m)), sizeof sock);
    text[len] = 0;
    char *data = memchr(text, '\n', len);
    if (data) *data++ = 0;
    else data = text + len;
    len -= data - text;

    if (sscanf(text, "play %d %d %d %d %d %d %d", &id, &play, &x, &y, &w, &h, &channel) == 7 && sock >= 0) {
        struct tile *t = find(id, true);
        if (!t) { tell("ended %d %d the display has no layer left for this tile", id, play); close(sock); return true; }
        stop(t);
        t->play = play;
        t->x = x; t->y = y; t->w = w; t->h = h;
        t->sock = sock;
        fcntl(sock, F_SETFL, O_NONBLOCK);
        t->rest = malloc(PACKET_MAX + READ);
        t->making = malloc(PICTURE_MAX);         /* the system gives memory only for the part that is used */
        if (!t->rest || !t->making) die("no memory left");
        t->refused = t->slow = false;
        t->pictures = t->given = t->done = 0;
        t->room = INSIDE;
        t->timed = false;
        t->credit = 0;
        t->last = now;
        t->retry = 0;
        start(&t->s, channel, data, len, !t->reorders);
        return true;
    }
    if (sock >= 0) close(sock);
    if (sscanf(text, "stop %d", &id) == 1) {
        struct tile *t = find(id, false);
        if (t) stop(t);
    } else if (sscanf(text, "label %d %d %d %d %d", &id, &x, &y, &w, &h) == 5) {
        struct tile *t = find(id, true);
        if (t) label(t, x, y, w, h, (uint8_t *)data, len);
    } else if (sscanf(text, "close %d", &id) == 1) {
        struct tile *t = find(id, false);
        if (t) { stop(t); if (t->label_fb) label(t, 0, 0, 0, 0, NULL, 0); t->used = t->reorders = false; }
    }
    return true;
}

/* ---------------------------------------------------------------- start */
static bool has_format(int dev, int type, uint32_t wanted)
{
    for (struct v4l2_fmtdesc d = { .type = type }; !call(dev, VIDIOC_ENUM_FMT, &d); d.index++)
        if (d.pixelformat == wanted) return true;
    return false;
}

static void find_decoder(void)
{
    bool nv12 = false, yu12 = false;
    for (struct plane *p = planes; p < planes + pairs; p++) {   /* what the display can show */
        uint32_t formats[256];
        struct drm_mode_get_plane g = { .plane_id = p->id, .count_format_types = 256, .format_type_ptr = P(formats) };
        if (call(card, DRM_IOCTL_MODE_GETPLANE, &g)) continue;
        for (unsigned i = 0; i < g.count_format_types && i < 256; i++) {
            nv12 |= formats[i] == DRM_FORMAT_NV12;
            yu12 |= formats[i] == DRM_FORMAT_YUV420;
        }
    }
    for (int i = 0; i < 64 && !format; i++) {
        snprintf(decoder, sizeof decoder, "/dev/video%d", i);
        int dev = open(decoder, O_RDWR | O_NONBLOCK | O_CLOEXEC);
        if (dev < 0) continue;
        if (has_format(dev, IN, V4L2_PIX_FMT_H264))   /* NV12 first: it is two thirds of the work for the display chip */
            format = nv12 && has_format(dev, OUT, V4L2_PIX_FMT_NV12) ? DRM_FORMAT_NV12 : yu12 && has_format(dev, OUT, V4L2_PIX_FMT_YUV420) ? DRM_FORMAT_YUV420 : 0;
        close(dev);
    }
    if (!format) die("no decoder chip for H.264 found (bcm2835-codec)");
}

static int compare(const void *a, const void *b)
{
    const struct plane *p = a, *q = b;
    return p->zpos != q->zpos ? (p->zpos > q->zpos ? 1 : -1) : p->id > q->id ? 1 : -1;
}

static void props(uint32_t obj, uint32_t kind, int n, const char *const *names, uint32_t *ids, uint64_t *values)
{
    uint32_t got[64];
    uint64_t value[64];
    struct drm_mode_obj_get_properties g = { .props_ptr = P(got), .prop_values_ptr = P(value), .count_props = 64, .obj_id = obj, .obj_type = kind };
    if (call(card, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &g)) die("the display does not answer: %s", strerror(errno));
    for (unsigned i = 0; i < g.count_props && i < 64; i++) {
        struct drm_mode_get_property p = { .prop_id = got[i] };
        call(card, DRM_IOCTL_MODE_GETPROPERTY, &p);
        for (int k = 0; k < n; k++) if (!strcmp(p.name, names[k])) { ids[k] = got[i]; values[k] = value[i]; }
    }
}

static bool open_screen(const char *path)        /* false: no screen on this one */
{
    static struct drm_mode_modeinfo modes[256];
    uint32_t crtcs[8], connectors[8], encoders[16], ids[64], connector = 0, index = 0;
    if ((card = open(path, O_RDWR | O_CLOEXEC)) < 0) return false;
    struct drm_mode_card_res r = { .crtc_id_ptr = P(crtcs), .connector_id_ptr = P(connectors), .encoder_id_ptr = P(encoders), .count_crtcs = 8, .count_connectors = 8, .count_encoders = 16 };
    struct drm_mode_get_connector c = { 0 };
    if (call(card, DRM_IOCTL_SET_CLIENT_CAP, &(struct drm_set_client_cap){ DRM_CLIENT_CAP_ATOMIC, 1 }) || call(card, DRM_IOCTL_MODE_GETRESOURCES, &r)) goto no;
    for (unsigned i = 0; i < r.count_connectors && i < 8 && !connector; i++) {
        c = (struct drm_mode_get_connector){ .connector_id = connectors[i] };   /* the kernel looks at the cable */
        if (call(card, DRM_IOCTL_MODE_GETCONNECTOR, &c)) continue;
        c = (struct drm_mode_get_connector){ .connector_id = connectors[i], .modes_ptr = P(modes), .count_modes = 256, .encoders_ptr = P(encoders), .count_encoders = 16 };
        if (!call(card, DRM_IOCTL_MODE_GETCONNECTOR, &c) && c.connection == 1 && c.count_modes && c.count_encoders) connector = connectors[i];
    }
    if (!connector) goto no;
    if (call(card, DRM_IOCTL_AUTH_MAGIC, &(struct drm_auth){ 0 }) && errno == EACCES) die("another program uses the screen, for example a desktop");

    struct drm_mode_modeinfo *mode = NULL;       /* the one that the screen prefers, if the chip can do it */
    for (unsigned i = 0; i < c.count_modes && i < 256; i++)
        if (modes[i].hdisplay <= 1920 && modes[i].vdisplay <= 1200 && (!mode || (modes[i].type & DRM_MODE_TYPE_PREFERRED && !(mode->type & DRM_MODE_TYPE_PREFERRED)))) mode = &modes[i];
    if (!mode) mode = modes;
    screen_w = mode->hdisplay;
    screen_h = mode->vdisplay;
    screen_hz = mode->vrefresh;

    struct drm_mode_get_encoder e = { .encoder_id = encoders[0] };
    call(card, DRM_IOCTL_MODE_GETENCODER, &e);
    while (index < r.count_crtcs && !(e.possible_crtcs >> index & 1)) index++;
    if (index >= r.count_crtcs) goto no;
    crtc = crtcs[index];

    struct drm_mode_get_plane_res all = { .plane_id_ptr = P(ids), .count_planes = 64 };
    static struct plane found[64];
    int n = 0;
    if (call(card, DRM_IOCTL_MODE_GETPLANERESOURCES, &all)) goto no;
    for (unsigned i = 0; i < all.count_planes && i < 64; i++) {
        struct drm_mode_get_plane g = { .plane_id = ids[i] };
        uint64_t values[PROPS] = { 0 };
        if (call(card, DRM_IOCTL_MODE_GETPLANE, &g) || !(g.possible_crtcs >> index & 1)) continue;
        found[n].id = ids[i];
        props(ids[i], DRM_MODE_OBJECT_PLANE, PROPS, prop_names, found[n].prop, values);
        found[n].type = values[TYPE];
        found[n++].zpos = values[ZPOS];
    }
    if (n < 2) goto no;
    qsort(found, n, sizeof *found, compare);
    if (n > TILES * 2) n = TILES * 2;

    /* The lower half shows videos and the upper half names. The bottom layer is the last choice, some chips want it to fill the screen. */
    pairs = n / 2;
    memcpy(planes, found, n * sizeof *planes);
    for (int i = 0; i < pairs; i++) {
        tiles[i].video = &planes[(i + 1) % pairs];
        tiles[i].label = &planes[n - pairs + i];
        tiles[i].sock = tiles[i].dev = -1;
        tiles[i].next = tiles[i].sent = tiles[i].shown = -1;
    }
    for (int i = pairs; i < TILES; i++) tiles[i].sock = tiles[i].dev = tiles[i].sent = -1;

    const char *const names[] = { "CRTC_ID", "MODE_ID", "ACTIVE" };
    uint32_t id[3] = { 0 };
    uint64_t value[3];
    struct drm_mode_create_blob blob = { .data = P(mode), .length = sizeof *mode };
    props(connector, DRM_MODE_OBJECT_CONNECTOR, 1, names, id, value);
    uint32_t connector_crtc = id[0];
    props(crtc, DRM_MODE_OBJECT_CRTC, 3, names, id, value);
    if (call(card, DRM_IOCTL_MODE_CREATEPROPBLOB, &blob)) die("the display does not take its own mode: %s", strerror(errno));
    object(connector); set(connector_crtc, crtc);
    object(crtc); set(id[1], blob.blob_id); set(id[2], 1);
    for (int i = 0; i < n; i++) layer_off(&planes[i]);
    if (commit(DRM_MODE_ATOMIC_ALLOW_MODESET)) die("the display does not start: %s", strerror(errno));
    fprintf(stderr, "vvplay: %s, screen %ux%u at %u Hz, up to %d tiles\n", path, screen_w, screen_h, mode->vrefresh, pairs);
    return true;
no:
    close(card);
    return false;
}

int main(int argc, char **argv)
{
    signal(SIGTERM, SIG_IGN);                    /* it ends when piscreen.py ends, which may want to say something first */
    signal(SIGINT, SIG_IGN);
    if (argc > 1) stall = atof(argv[1]);
    bool found = false;
    for (int i = 0; i < 8 && !found; i++) {
        char path[32];
        snprintf(path, sizeof path, "/dev/dri/card%d", i);
        found = open_screen(path);
    }
    if (!found) die("no screen found: is the HDMI cable in, and is the screen on?");
    find_decoder();
    tell("screen %u %u %d %u", screen_w, screen_h, pairs, screen_hz);

    struct pollfd f[2] = { { .fd = 0, .events = POLLIN }, { .fd = card, .events = POLLIN } };
    for (bool playing = false;;) {
        if (poll(f, 2, flipping ? 100 : playing ? TICK : -1) < 0 && errno != EINTR) die("%s", strerror(errno));
        struct timespec c;
        clock_gettime(CLOCK_MONOTONIC, &c);
        double pause = -now;
        now = c.tv_sec + c.tv_nsec / 1e9;
        pause += now;
        if (f[0].revents) while (message());
        if (f[1].revents) flipped();
        playing = false;
        for (struct tile *t = tiles; t < tiles + TILES; t++) {
            if (t->sock < 0) continue;
            if (pause > LATE / 4) t->credit += pause;        /* this program stood still, so the decoder is not too slow */
            take_pictures(t);
            read_camera(t);
            release(t);
            stay_live(t);
            t->reorders |= t->s.b_pictures;
            if (t->sock >= 0 && t->s.end[0]) end(t, t->s.end);
            char why[80];
            if (t->sock >= 0 && now - t->last > stall) {
                snprintf(why, sizeof why, "no picture for %.0f seconds, %u before that", stall, t->pictures);
                end(t, why);
            }
            playing |= t->sock >= 0;
        }
        settle();
        if (!flipping) flip();
    }
}
