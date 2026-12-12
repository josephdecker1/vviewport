/* Runs player/stream.h without a camera and without a decoder. test_stream.py builds and starts it.
 *
 * stream_test <file> <channel> <bytes of parameter sets> <step> <pause>
 *     The file has the parameter sets and then everything that the connection brings. It comes in steps of so many bytes.
 *     After each picture no buffer is free for <pause> steps. Prints the pictures and what the stream knows at the end.
 *     With -<pause> the stream then leaves out everything until the next key picture.
 * stream_test ... keep      as above, and the parameter sets stay as they are (the camera sent B pictures)
 * stream_test <file> <channel> <bytes of parameter sets> fuzz <rounds>
 *     Damages the data in many ways. It must not crash, and the sanitizers must not find anything.
 */
#include "../player/stream.h"
#include <assert.h>

static int room = 1 << 16, busy, pause_for, pictures;
static bool quiet, late, keep;

static bool take_buffer(struct stream *s)
{
    if (busy > 0) return false;
    s->out = malloc(room);                       /* of its own for each picture, so that the sanitizer sees each wrong byte */
    s->size = room;
    s->used = 0;
    return true;
}

static void give_picture(struct stream *s)
{
    assert(s->out && s->used > 0 && s->used <= s->size);
    pictures++;
    if (!quiet) {
        printf("picture ");
        for (int i = 0; i < s->used; i++) printf("%02x", s->out[i]);
        printf("\n");
    }
    free(s->out);
    busy = pause_for;
}

static unsigned seed = 1;
static unsigned any(unsigned n) { seed = seed * 1103515245 + 12345; return (seed >> 8) % n; }

/* As read_camera() in vvplay.c */
static void run(const uint8_t *sets, int sets_len, const uint8_t *d, int len, int channel, int step)
{
    struct stream s;
    uint8_t *buf = malloc(PACKET_MAX + (16 << 10));
    int have = 0, at = 0;
    start(&s, channel, sets, sets_len, !keep);
    while (!s.end[0]) {
        int n = step ? step : 1 + (int)any(3000);
        if (n > len - at) n = len - at;
        if (n > PACKET_MAX + (16 << 10) - have) n = PACKET_MAX + (16 << 10) - have;
        uint8_t *part = malloc(have + n + !(have + n));   /* exactly as large as the data */
        memcpy(part, buf, have);
        memcpy(part + have, d + at, n);
        at += n;
        have += n;
        int used = feed(&s, part, have);
        assert(used >= 0 && used <= have);
        have -= used;
        memcpy(buf, part + used, have);
        free(part);
        if (at == len && !used && !busy) break;
        if (late && busy > 0 && s.key && !s.out) skip(&s);
        if (busy > 0) busy--;
    }
    if (!quiet) printf("size %dx%d%s%s\nend %s\nleft %d\n", s.sps.w, s.sps.h, s.sps.bt601 ? " bt601" : " bt709", s.sps.full ? " full" : "", s.end, have);
    free(s.out);
    free(buf);
}

int main(int argc, char **argv)
{
    assert(argc == 6 || argc == 7);
    static uint8_t file[8 << 20];
    FILE *f = fopen(argv[1], "rb");
    int len = fread(file, 1, sizeof file, f), channel = atoi(argv[2]), sets = atoi(argv[3]);
    fclose(f);
    keep = argc > 6 && !strcmp(argv[6], "keep");
    if (strcmp(argv[4], "fuzz")) {
        pause_for = abs(atoi(argv[5]));
        late = argv[5][0] == '-';
        run(file, sets, file + sets, len - sets, channel, atoi(argv[4]));
        return 0;
    }
    quiet = true;
    uint8_t *bad = malloc(len * 2);
    for (int round = 0; round < atoi(argv[5]); round++) {
        int n = len, first = sets;
        seed = round + 1;
        memcpy(bad, file, len);
        for (int i = any(2) ? any(3) : any(20); i >= 0; i--) {
            int at = any(n), size = 1 + any(40);
            if (size > n - at) size = n - at;
            switch (any(5)) {
            case 0: bad[at] = any(256); break;
            case 1: bad[at] ^= 1 << any(8); break;
            case 2: memset(bad + at, any(2) * 255, size); break;
            case 3: if (at >= first) { memmove(bad + at, bad + at + size, n - at - size); n -= size; } break;   /* lost */
            case 4: if (at >= first && n + size < len * 2) { memmove(bad + at + size, bad + at, n - at); n += size; } break;   /* twice */
            }
            if (n <= first) { n = len; memcpy(bad, file, len); }
        }
        room = any(2) ? 1 << 16 : 1 + any(3000);
        pause_for = any(3);
        late = any(2);
        keep = any(2);
        busy = 0;
        run(bad, first, bad + first, n - first, channel, 0);
    }
    free(bad);
    printf("%d pictures\n", pictures);
}
