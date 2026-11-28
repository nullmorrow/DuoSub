#ifndef DUOSUB_SUBTITLE_COMPOSITOR_H
#define DUOSUB_SUBTITLE_COMPOSITOR_H

#include <ass/ass.h>
#include <stdint.h>
#include <string.h>

typedef struct { int left, top, right, bottom; } SubtitleBounds;

static inline int subtitle_empty(SubtitleBounds r) {
    return r.left >= r.right || r.top >= r.bottom;
}

static inline SubtitleBounds subtitle_union(SubtitleBounds a, SubtitleBounds b) {
    if (subtitle_empty(a)) return b;
    if (subtitle_empty(b)) return a;
    SubtitleBounds r = {a.left < b.left ? a.left : b.left, a.top < b.top ? a.top : b.top,
                        a.right > b.right ? a.right : b.right, a.bottom > b.bottom ? a.bottom : b.bottom};
    return r;
}

static inline SubtitleBounds subtitle_clip(SubtitleBounds r, int width, int height) {
    if (r.left < 0) r.left = 0;
    if (r.top < 0) r.top = 0;
    if (r.right > width) r.right = width;
    if (r.bottom > height) r.bottom = height;
    if (subtitle_empty(r)) return (SubtitleBounds){0, 0, 0, 0};
    return r;
}

static inline SubtitleBounds subtitle_image_bounds(const ASS_Image *image, int width, int height) {
    // Wide sums avoid overflow before clipping off-screen images.
    int64_t right = (int64_t)image->dst_x + image->w;
    int64_t bottom = (int64_t)image->dst_y + image->h;
    SubtitleBounds r = {image->dst_x, image->dst_y,
                        (int)(right > width ? width : right), (int)(bottom > height ? height : bottom)};
    return subtitle_clip(r, width, height);
}

static inline SubtitleBounds subtitle_bounds(const ASS_Image *images, int width, int height) {
    SubtitleBounds bounds = {0, 0, 0, 0};
    for (const ASS_Image *image = images; image; image = image->next) {
        if ((image->color & 255) == 255 || image->w <= 0 || image->h <= 0) continue;
        bounds = subtitle_union(bounds, subtitle_image_bounds(image, width, height));
    }
    return bounds;
}

/* Exactly (value + 127) / 255 for all weighted channel sums, 0..65025. */
static inline unsigned subtitle_div255(unsigned value) {
    value += 128;
    return (value + (value >> 8)) >> 8;
}

static inline void subtitle_composite(void *pixels, unsigned stride, const ASS_Image *images,
                                     SubtitleBounds repaint, int width, int height) {
    if (subtitle_empty(repaint)) return;
    for (int y = repaint.top; y < repaint.bottom; ++y)
        memset((uint8_t *)pixels + (size_t)y * stride + (size_t)repaint.left * 4,
               0, (size_t)(repaint.right - repaint.left) * 4);
    for (const ASS_Image *image = images; image; image = image->next) {
        unsigned opacity = 255 - (image->color & 255);
        if (!opacity || image->w <= 0 || image->h <= 0) continue;
        SubtitleBounds r = subtitle_image_bounds(image, width, height);
        unsigned red = image->color >> 24;
        unsigned green = (image->color >> 16) & 255;
        unsigned blue = (image->color >> 8) & 255;
        for (int y = r.top; y < r.bottom; ++y) {
            const uint8_t *mask = image->bitmap + (size_t)(y - image->dst_y) * image->stride;
            uint8_t *p = (uint8_t *)pixels + (size_t)y * stride + (size_t)r.left * 4;
            for (int x = r.left; x < r.right; ++x, p += 4) {
                unsigned alpha = subtitle_div255(mask[x - image->dst_x] * opacity);
                if (!alpha) continue;
                unsigned inverse = 255 - alpha;
                // Android RGBA bytes hold premultiplied source-over output.
                p[0] = (uint8_t)subtitle_div255(red * alpha + p[0] * inverse);
                p[1] = (uint8_t)subtitle_div255(green * alpha + p[1] * inverse);
                p[2] = (uint8_t)subtitle_div255(blue * alpha + p[2] * inverse);
                p[3] = (uint8_t)(alpha + subtitle_div255(p[3] * inverse));
            }
        }
    }
}
#endif
