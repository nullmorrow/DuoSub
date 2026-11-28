#include <jni.h>
#include <android/bitmap.h>
#include <ass/ass.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "subtitle_compositor.h"

typedef struct {
    ASS_Library *library;
    ASS_Renderer *renderer;
    ASS_Track *track;
    int width, height, storage_width, storage_height;
    double aspect;
    int dirty;
    SubtitleBounds previous;
} Context;

static void fail(JNIEnv *env, const char *message) {
    jclass type = (*env)->FindClass(env, "java/lang/IllegalStateException");
    if (type) (*env)->ThrowNew(env, type, message);
}

/* Used for families the PC could not send (e.g. a font library on an offline network drive). */
static const char *default_font(void) {
    static const char *candidates[] = {
        "/system/fonts/NotoSansCJK-Regular.ttc", "/system/fonts/NotoSerifCJK-Regular.ttc",
        "/system/fonts/NotoSansSC-Regular.otf", "/system/fonts/DroidSansFallbackFull.ttf",
        "/system/fonts/DroidSansFallback.ttf", "/system/fonts/Roboto-Regular.ttf", NULL};
    for (int i = 0; candidates[i]; ++i)
        if (access(candidates[i], R_OK) == 0) return candidates[i];
    return NULL;
}

JNIEXPORT jlong JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeCreate(JNIEnv *env, jobject self) {
    (void)self;
    Context *ctx = calloc(1, sizeof(*ctx));
    if (ctx) {
        ctx->library = ass_library_init();
        if (ctx->library) ctx->renderer = ass_renderer_init(ctx->library);
    }
    if (!ctx || !ctx->renderer) {
        if (ctx && ctx->library) ass_library_done(ctx->library);
        free(ctx);
        jclass type = (*env)->FindClass(env, "java/lang/OutOfMemoryError");
        if (type) (*env)->ThrowNew(env, type, "Cannot initialize libass");
        return 0;
    }
    ass_set_fonts(ctx->renderer, default_font(), "sans-serif", ASS_FONTPROVIDER_NONE, NULL, 0);
    ctx->dirty = 1;
    return (jlong)(intptr_t)ctx;
}

JNIEXPORT void JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeFont(
        JNIEnv *env, jobject self, jlong handle, jstring name, jbyteArray bytes) {
    (void)self;
    Context *ctx = (Context *)(intptr_t)handle;
    const char *filename = (*env)->GetStringUTFChars(env, name, NULL);
    jbyte *data = (*env)->GetByteArrayElements(env, bytes, NULL);
    if (filename && data) {
        ass_add_font(ctx->library, filename, (char *)data, (*env)->GetArrayLength(env, bytes));
        ctx->dirty = 1;
    }
    if (data) (*env)->ReleaseByteArrayElements(env, bytes, data, JNI_ABORT);
    if (filename) (*env)->ReleaseStringUTFChars(env, name, filename);
}

JNIEXPORT void JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeFontsReady(
        JNIEnv *env, jobject self, jlong handle) {
    (void)env; (void)self;
    Context *ctx = (Context *)(intptr_t)handle;
    ass_set_fonts(ctx->renderer, default_font(), "sans-serif", ASS_FONTPROVIDER_NONE, NULL, 1);
    ctx->dirty = 1;
}

JNIEXPORT void JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeLoad(
        JNIEnv *env, jobject self, jlong handle, jbyteArray bytes) {
    (void)self;
    Context *ctx = (Context *)(intptr_t)handle;
    jsize length = (*env)->GetArrayLength(env, bytes);
    char *data = malloc((size_t)length + 1);
    if (!data) {
        jclass type = (*env)->FindClass(env, "java/lang/OutOfMemoryError");
        if (type) (*env)->ThrowNew(env, type, "ASS allocation failed");
        return;
    }
    (*env)->GetByteArrayRegion(env, bytes, 0, length, (jbyte *)data);
    if ((*env)->ExceptionCheck(env)) { free(data); return; }
    data[length] = '\0';
    ASS_Track *track = ass_read_memory(ctx->library, data, (size_t)length, "UTF-8");
    free(data);
    if (!track) { fail(env, "Invalid ASS file"); return; }
    if (ctx->track) ass_free_track(ctx->track);
    ctx->track = track;
    ctx->dirty = 1;
}

JNIEXPORT jboolean JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeRender(
        JNIEnv *env, jobject self, jlong handle, jobject bitmap, jlong time_ms,
        jint storage_width, jint storage_height, jdouble aspect, jintArray regions) {
    (void)self;
    Context *ctx = (Context *)(intptr_t)handle;
    AndroidBitmapInfo info;
    if (AndroidBitmap_getInfo(env, bitmap, &info) != ANDROID_BITMAP_RESULT_SUCCESS ||
        info.format != ANDROID_BITMAP_FORMAT_RGBA_8888) {
        fail(env, "Expected ARGB_8888 bitmap"); return JNI_FALSE;
    }
    if (ctx->width != (int)info.width || ctx->height != (int)info.height ||
        ctx->storage_width != storage_width || ctx->storage_height != storage_height || ctx->aspect != aspect) {
        ctx->width = (int)info.width;
        ctx->height = (int)info.height;
        ctx->storage_width = storage_width;
        ctx->storage_height = storage_height;
        ctx->aspect = aspect;
        ass_set_frame_size(ctx->renderer, ctx->width, ctx->height);
        ass_set_storage_size(ctx->renderer, storage_width, storage_height);
        ass_set_pixel_aspect(ctx->renderer, aspect);
        ctx->dirty = 1;
    }
    int changed = 0;
    ASS_Image *images = ctx->track ? ass_render_frame(ctx->renderer, ctx->track, time_ms, &changed) : NULL;
    if (!changed && !ctx->dirty) return JNI_FALSE;
    ctx->dirty = 1;  // Retry if locking fails after libass has consumed its change flag.
    jint old[4];
    (*env)->GetIntArrayRegion(env, regions, 0, 4, old);
    if ((*env)->ExceptionCheck(env)) return JNI_FALSE;
    SubtitleBounds current = subtitle_bounds(images, ctx->width, ctx->height);
    SubtitleBounds dirty = subtitle_union(ctx->previous, current);
    SubtitleBounds stale = {old[0], old[1], old[2], old[3]};
    SubtitleBounds repaint = subtitle_union(dirty, stale);
    repaint = subtitle_clip(repaint, ctx->width, ctx->height);
    void *pixels;
    if (AndroidBitmap_lockPixels(env, bitmap, &pixels) != ANDROID_BITMAP_RESULT_SUCCESS) {
        fail(env, "Cannot lock subtitle bitmap"); return JNI_FALSE;
    }
    subtitle_composite(pixels, info.stride, images, repaint, ctx->width, ctx->height);
    AndroidBitmap_unlockPixels(env, bitmap);
    jint result[8] = {dirty.left, dirty.top, dirty.right, dirty.bottom,
                      current.left, current.top, current.right, current.bottom};
    (*env)->SetIntArrayRegion(env, regions, 0, 8, result);
    ctx->previous = current;
    ctx->dirty = 0;
    return JNI_TRUE;
}

JNIEXPORT void JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeRelease(JNIEnv *env, jobject self, jlong handle) {
    (void)env; (void)self;
    Context *ctx = (Context *)(intptr_t)handle;
    if (!ctx) return;
    if (ctx->track) ass_free_track(ctx->track);
    ass_renderer_done(ctx->renderer);
    ass_library_done(ctx->library);
    free(ctx);
}

JNIEXPORT void JNICALL Java_app_duosub_tablet_SubtitleRenderer_nativeInvalidate(JNIEnv *env, jobject self, jlong handle) {
    (void)env; (void)self;
    ((Context *)(intptr_t)handle)->dirty = 1;
}
