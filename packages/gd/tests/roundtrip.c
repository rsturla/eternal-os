#include <gd.h>
#include <string.h>

static void *jpeg(gdImagePtr image, int *size) {
    return gdImageJpegPtr(image, size, 90);
}

static const struct codec {
    const char *name;
    void *(*encode)(gdImagePtr, int *);
    gdImagePtr (*decode)(int, void *);
} codecs[] = {
    {"png", gdImagePngPtr, gdImageCreateFromPngPtr},
    {"jpeg", jpeg, gdImageCreateFromJpegPtr},
    {"webp", gdImageWebpPtr, gdImageCreateFromWebpPtr},
    {"tiff", gdImageTiffPtr, gdImageCreateFromTiffPtr},
    {"avif", gdImageAvifPtr, gdImageCreateFromAvifPtr},
};

int main(int argc, char **argv) {
    const struct codec *codec = NULL;
    if (argc != 2) return 1;
    for (size_t i = 0; i < sizeof codecs / sizeof codecs[0]; i++)
        if (!strcmp(argv[1], codecs[i].name)) codec = &codecs[i];
    if (!codec) return 2;

    gdImagePtr image = gdImageCreateTrueColor(4, 4);
    if (!image) return 3;
    gdImageFilledRectangle(image, 0, 0, 3, 3, gdTrueColor(255, 0, 0));
    int size = 0;
    void *data = codec->encode(image, &size);
    gdImageDestroy(image);
    if (!data || size <= 0) return 4;

    gdImagePtr decoded = codec->decode(size, data);
    gdFree(data);
    if (!decoded) return 5;
    int shape = gdImageSX(decoded) == 4 && gdImageSY(decoded) == 4;
    int pixel = gdImageGetTrueColorPixel(decoded, 1, 1);
    gdImageDestroy(decoded);
    if (!shape || gdTrueColorGetRed(pixel) < 200) return 6;
    if ((!strcmp(codec->name, "png") || !strcmp(codec->name, "jpeg")) &&
        (gdTrueColorGetRed(pixel) < 245 || gdTrueColorGetGreen(pixel) > 10 ||
         gdTrueColorGetBlue(pixel) > 10)) return 7;
    return 0;
}
