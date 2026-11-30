/* freestanding build: the memory functions minimp3 uses (defined in replayeditor.c / mp3dec.c) */
#ifndef SHIM_STRING_H
#define SHIM_STRING_H
typedef unsigned int size_t;
void *__cdecl memcpy(void *, const void *, size_t);
void *__cdecl memset(void *, int, size_t);
void *__cdecl memmove(void *, const void *, size_t);
#pragma intrinsic(memcpy, memset)
#endif
