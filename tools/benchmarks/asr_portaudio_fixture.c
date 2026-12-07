/* Delivers an identical non-silent mono input to both recorders, without
 * opening an audio device. The driver feeds the entire clip before stop. */
#include <stdatomic.h>
#include <stddef.h>

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT
#endif

typedef int (*Callback)(const void *, void *, unsigned long, const void *, unsigned long, void *);

static struct {
    Callback callback;
    void *user;
    unsigned long frames;
    atomic_int ready;
    atomic_int active;
} input;

EXPORT void fixture_configure(unsigned long frames) {
    input.frames = frames;
    atomic_store(&input.ready, 0);
}

EXPORT int fixture_ready(void) {
    return atomic_load(&input.ready);
}

EXPORT int Pa_OpenDefaultStream(void **stream, int in, int out, unsigned long format,
                                double rate, unsigned long block, Callback callback, void *user) {
    if (in != 1 || out != 0 || format != 1 || rate != 16000 || block != 0) {
        return -1;
    }
    input.callback = callback;
    input.user = user;
    *stream = &input;
    return 0;
}

EXPORT int Pa_StartStream(void *stream) {
    float samples[320];
    for (int i = 0; i < 320; i++) {
        samples[i] = (float)((i % 64) - 32) / 256.0f;
    }
    atomic_store(&input.active, 1);
    for (unsigned long remaining = input.frames; remaining;) {
        unsigned long count = remaining < 320 ? remaining : 320;
        if (input.callback(samples, NULL, count, NULL, 0, input.user)) {
            atomic_store(&input.active, 0);
            break;
        }
        remaining -= count;
    }
    atomic_store(&input.ready, 1);
    return 0;
}

EXPORT int Pa_IsStreamActive(void *stream) {
    return atomic_load(&input.active);
}

EXPORT int Pa_CloseStream(void *stream) {
    atomic_store(&input.active, 0);
    return 0;
}

EXPORT const char *Pa_GetErrorText(int error) {
    return "Unexpected fixture stream configuration";
}
