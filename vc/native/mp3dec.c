/* mp3 -> 16-bit stereo PCM for the MUSIC track (minimp3, CC0: minimp3.h,
   minimp3_LICENSE.txt). Built without the C runtime like replayeditor.c. */
#define MINIMP3_IMPLEMENTATION
#include "minimp3.h"

#pragma function(memmove)
void *__cdecl memmove(void *d, const void *s, size_t n)
{
    unsigned char *p = (unsigned char *)d;
    const unsigned char *q = (const unsigned char *)s;
    if (p < q) while (n--) *p++ = *q++;
    else { p += n; q += n; while (n--) *--p = *--q; }
    return d;
}

static mp3dec_t g_dec;
static short g_frame[MINIMP3_MAX_SAMPLES_PER_FRAME];

/* a Xing / Info (VBR header) frame: no audio */
static int is_tag_frame(const unsigned char *f, int n)
{
    int i;
    for (i = 4; i + 4 <= n && i < 64; i++)
        if ((f[i] == 'X' && f[i + 1] == 'i' && f[i + 2] == 'n' && f[i + 3] == 'g')
            || (f[i] == 'I' && f[i + 1] == 'n' && f[i + 2] == 'f' && f[i + 3] == 'o')) return 1;
    return 0;
}

/* mp3 data -> out (stereo frames, interleaved L R; mono doubled). out == 0:
   only count. Returns the number of stereo frames (count: an upper bound),
   *hz = sample rate of the first layer III frame (frames of another rate are
   skipped). A frame that cannot be decoded (bit reservoir after a cut) is
   silence of its length, so the timing stays. */
int mp3_decode(const unsigned char *p, int len, short *out, int cap, int *hz)
{
    mp3dec_frame_info_t fi;
    int n = 0, rate = 0, first = 1, s, i;
    if (len > 10 && p[0] == 'I' && p[1] == 'D' && p[2] == '3') {          /* ID3v2 tag */
        int sz = ((p[6] & 0x7F) << 21) | ((p[7] & 0x7F) << 14) | ((p[8] & 0x7F) << 7) | (p[9] & 0x7F);
        sz += 10 + ((p[5] & 0x10) ? 10 : 0);
        if (sz < len) { p += sz; len -= sz; }
    }
    mp3dec_init(&g_dec);
    while (len > 0) {
        fi.frame_bytes = fi.frame_offset = fi.layer = fi.hz = fi.channels = 0;   /* no frame found: stays 0 */
        s = mp3dec_decode_frame(&g_dec, p, len, out ? g_frame : 0, &fi);
        if (!fi.frame_bytes) break;
        if (fi.layer == 3 && fi.frame_bytes > fi.frame_offset) {
            int full = fi.hz >= 32000 ? 1152 : 576;
            if (first && is_tag_frame(p + fi.frame_offset, fi.frame_bytes - fi.frame_offset)) s = -1;
            first = 0;
            if (!rate && s >= 0) rate = fi.hz;
            if (s >= 0 && fi.hz == rate) {
                int got = s;                                              /* 0: not decodable -> silence */
                if (!s) s = full;
                for (i = 0; out && i < s && n + i < cap; i++) {
                    short l = 0, r = 0;
                    if (got && fi.channels == 2) { l = g_frame[2 * i]; r = g_frame[2 * i + 1]; }
                    else if (got) l = r = g_frame[i];
                    out[2 * (n + i)] = l; out[2 * (n + i) + 1] = r;
                }
                n += s;
            }
        }
        p += fi.frame_bytes; len -= fi.frame_bytes;
    }
    *hz = rate;
    return n;
}
