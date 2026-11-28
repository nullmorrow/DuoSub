#include "subtitle_compositor.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>

#define WIDTH 37
#define HEIGHT 23
#define STRIDE (WIDTH * 4 + 12)
#define SIZE (STRIDE * HEIGHT)

static unsigned state = 1234567;
static unsigned random_value(void) {
    state ^= state << 13; state ^= state >> 17; state ^= state << 5;
    return state;
}

/* The original full-frame division-based implementation, kept as the oracle. */
static void reference(uint8_t *pixels, const ASS_Image *images) {
    for (int y = 0; y < HEIGHT; ++y) memset(pixels + y * STRIDE, 0, WIDTH * 4);
    for (const ASS_Image *im = images; im; im = im->next) {
        unsigned opacity = 255 - (im->color & 255);
        unsigned red = im->color >> 24, green = (im->color >> 16) & 255, blue = (im->color >> 8) & 255;
        for (int y = 0; y < im->h; ++y) {
            int dy = im->dst_y + y;
            if (dy < 0 || dy >= HEIGHT) continue;
            for (int x = 0; x < im->w; ++x) {
                int dx = im->dst_x + x;
                if (dx < 0 || dx >= WIDTH) continue;
                unsigned alpha = (im->bitmap[y * im->stride + x] * opacity + 127) / 255;
                unsigned inverse = 255 - alpha;
                uint8_t *p = pixels + dy * STRIDE + dx * 4;
                p[0] = (uint8_t)((red * alpha + p[0] * inverse + 127) / 255);
                p[1] = (uint8_t)((green * alpha + p[1] * inverse + 127) / 255);
                p[2] = (uint8_t)((blue * alpha + p[2] * inverse + 127) / 255);
                p[3] = (uint8_t)(alpha + (p[3] * inverse + 127) / 255);
            }
        }
    }
}

int main(void) {
    for (unsigned n = 0; n <= 65025; ++n) assert(subtitle_div255(n) == (n + 127) / 255);
    uint8_t buffers[2][SIZE] = {{0}}, expected[SIZE] = {0};
    for (int y = 0; y < HEIGHT; ++y) {
        memset(buffers[0] + y * STRIDE + WIDTH * 4, 0xa5, 12);
        memset(buffers[1] + y * STRIDE + WIDTH * 4, 0xa5, 12);
        memset(expected + y * STRIDE + WIDTH * 4, 0xa5, 12);
    }
    SubtitleBounds previous = {0}, contents[2] = {{0}};
    for (int frame = 0; frame < 3000; ++frame) {
        ASS_Image images[5] = {{0}};
        uint8_t masks[5][24 * 16];
        int count = (int)(random_value() % 6);
        for (int i = 0; i < count; ++i) {
            images[i].w = 1 + random_value() % 20; images[i].h = 1 + random_value() % 16;
            images[i].stride = 24; images[i].bitmap = masks[i];
            images[i].dst_x = (int)(random_value() % 65) - 14;
            images[i].dst_y = (int)(random_value() % 45) - 12;
            images[i].color = random_value();
            if (frame % 7 == 0) images[i].color |= 255;
            if (frame % 11 == 0) images[i].color &= ~255u;
            images[i].next = i + 1 < count ? &images[i + 1] : NULL;
            for (int m = 0; m < 24 * 16; ++m) masks[i][m] = (uint8_t)random_value();
        }
        const ASS_Image *list = count ? images : NULL;
        int target = random_value() & 1;
        SubtitleBounds current = subtitle_bounds(list, WIDTH, HEIGHT);
        SubtitleBounds dirty = subtitle_union(previous, current);
        SubtitleBounds repaint = subtitle_union(dirty, contents[target]);
        subtitle_composite(buffers[target], STRIDE, list, repaint, WIDTH, HEIGHT);
        reference(expected, list);
        assert(memcmp(buffers[target], expected, SIZE) == 0);
        contents[target] = current; previous = current;
    }
    puts("PASS: 65026 rounding inputs; 3000 exact full-frame comparisons, clipping, overlap, alpha, padded stride, alternating/repeated buffers and empty frames.");
    return 0;
}
