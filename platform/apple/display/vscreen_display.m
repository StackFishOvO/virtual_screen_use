// vscreen_display.m — Production Apple display adapter (virtual display, primary switch, frame capture)
// Modes:
//   --probe                     Report display capabilities & TCC screen capture status (JSON)
//   --capture-virtual <out.png> Create virtual display, capture 1 real frame via dlsym(CGDisplayCreateImage), release
//   --capture-main <out.png>    Capture current main display frame (requires Screen Recording TCC)
//   --demo-switch               Create virtual display, switch primary via CGConfigureDisplayOrigin, verify & restore
//   --daemon                    Long-lived JSON Lines control process (create/set_primary/restore_primary/capture/status/release)
// Compile:
//   clang -fobjc-arc -O2 -framework Foundation -framework CoreGraphics -framework AppKit -framework ImageIO -framework UniformTypeIdentifiers vscreen_display.m -o vscreen_display

#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <AppKit/AppKit.h>
#import <ImageIO/ImageIO.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#import <dlfcn.h>
#include <math.h>
#include <signal.h>
#include <string.h>

@interface CGVirtualDisplayMode : NSObject
- (instancetype)initWithWidth:(NSUInteger)width height:(NSUInteger)height refreshRate:(double)refreshRate;
@end

@interface CGVirtualDisplayDescriptor : NSObject
@property (nonatomic, retain) dispatch_queue_t queue;
@property (nonatomic, copy) NSString *name;
@property (nonatomic) unsigned int maxPixelsWide;
@property (nonatomic) unsigned int maxPixelsHigh;
@property (nonatomic) CGSize sizeInMillimeters;
@property (nonatomic) unsigned int serialNum;
@property (nonatomic) unsigned int productID;
@property (nonatomic) unsigned int vendorID;
@property (nonatomic, copy) void (^terminationHandler)(id, id);
@end

@interface CGVirtualDisplaySettings : NSObject
@property (nonatomic) unsigned int hiDPI;
@property (nonatomic, retain) NSArray *modes;
@end

@interface CGVirtualDisplay : NSObject
@property (nonatomic, readonly) CGDirectDisplayID displayID;
- (instancetype)initWithDescriptor:(CGVirtualDisplayDescriptor *)descriptor;
- (BOOL)applySettings:(CGVirtualDisplaySettings *)settings;
@end

typedef CGImageRef (*CGDisplayCreateImageFn)(CGDirectDisplayID);

static CGVirtualDisplay *gDaemonVD = nil;
static BOOL gVDPrimary = NO;
static BOOL gDaemonShutdown = NO;
static NSArray<NSNumber *> *gBaselineIDs = nil;
static NSMutableDictionary<NSNumber *, NSValue *> *gOrigBounds = nil;
static CGDirectDisplayID gOrigMain = 0;
static dispatch_source_t gSigIntSrc = nil;
static dispatch_source_t gSigTermSrc = nil;

static void pumpRunLoop(NSTimeInterval s) {
    [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:s]];
}

static NSArray<NSNumber *> *activeDisplayIDs(void) {
    uint32_t count = 0;
    if (CGGetActiveDisplayList(0, NULL, &count) != kCGErrorSuccess || count == 0) return @[];
    CGDirectDisplayID ids[32];
    if (count > 32) count = 32;
    CGGetActiveDisplayList(count, ids, &count);
    NSMutableArray *out = [NSMutableArray array];
    for (uint32_t i = 0; i < count; i++) [out addObject:@(ids[i])];
    return out;
}

static NSArray<NSDictionary *> *describeActiveDisplays(void) {
    NSMutableArray<NSDictionary *> *displays = [NSMutableArray array];
    for (NSNumber *n in activeDisplayIDs()) {
        CGDirectDisplayID d = n.unsignedIntValue;
        CGRect b = CGDisplayBounds(d);
        [displays addObject:@{
            @"id": @(d),
            @"main": @((BOOL)CGDisplayIsMain(d)),
            @"builtin": @((BOOL)CGDisplayIsBuiltin(d)),
            @"active": @((BOOL)CGDisplayIsActive(d)),
            @"x": @(b.origin.x),
            @"y": @(b.origin.y),
            @"width": @(b.size.width),
            @"height": @(b.size.height),
        }];
    }
    return displays;
}

static BOOL writeJSON(NSDictionary *obj) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (!data) return NO;
    printf("%s\n", [[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] UTF8String]);
    fflush(stdout);
    return YES;
}

static BOOL saveCGImagePNG(CGImageRef img, NSString *path) {
    if (!img || !path.length) return NO;
    NSURL *url = [NSURL fileURLWithPath:path];
    CGImageDestinationRef dest = CGImageDestinationCreateWithURL((__bridge CFURLRef)url, (__bridge CFStringRef)UTTypePNG.identifier, 1, NULL);
    if (!dest) return NO;
    CGImageDestinationAddImage(dest, img, NULL);
    BOOL ok = CGImageDestinationFinalize(dest);
    CFRelease(dest);
    return ok;
}

static BOOL saveGrayThumb(CGImageRef img, NSString *path, size_t tw, size_t th) {
    if (!img || !path.length || tw == 0 || th == 0) return NO;
    uint8_t *buf = calloc(tw * th, 1);
    if (!buf) return NO;
    CGColorSpaceRef cs = CGColorSpaceCreateDeviceGray();
    CGContextRef ctx = CGBitmapContextCreate(buf, tw, th, 8, tw, cs, kCGImageAlphaNone);
    CGColorSpaceRelease(cs);
    if (!ctx) {
        free(buf);
        return NO;
    }
    CGContextSetInterpolationQuality(ctx, kCGInterpolationLow);
    CGContextDrawImage(ctx, CGRectMake(0, 0, (CGFloat)tw, (CGFloat)th), img);
    CGContextRelease(ctx);
    NSData *data = [NSData dataWithBytes:buf length:tw * th];
    free(buf);
    return [data writeToFile:path atomically:YES];
}

static CGVirtualDisplay *createVirtualDisplayWithSerial(unsigned int width, unsigned int height, NSString *name, unsigned int serial, double refreshRate) {
    Class D   = NSClassFromString(@"CGVirtualDisplay");
    Class Des = NSClassFromString(@"CGVirtualDisplayDescriptor");
    Class Set = NSClassFromString(@"CGVirtualDisplaySettings");
    Class Mod = NSClassFromString(@"CGVirtualDisplayMode");
    if (!D || !Des || !Set || !Mod) return nil;

    for (int attempt = 1; attempt <= 12; attempt++) {
        CGVirtualDisplayDescriptor *desc = [[Des alloc] init];
        desc.queue = dispatch_get_main_queue();
        desc.name = name ?: @"VirtualScreen";
        desc.maxPixelsWide = width;
        desc.maxPixelsHigh = height;
        desc.sizeInMillimeters = CGSizeMake(520, 290);
        desc.serialNum = serial;
        desc.productID = 0x0001;
        desc.vendorID = 0x5678;

        CGVirtualDisplay *vd = [[D alloc] initWithDescriptor:desc];
        if (!vd) {
            pumpRunLoop(0.35);
            continue;
        }
        // IMPORTANT: refreshRate MUST be double (ObjC encoding d24)
        double rate = (refreshRate >= 30.0 && refreshRate <= 240.0) ? refreshRate : 60.0;
        CGVirtualDisplayMode *mPrimary = [[Mod alloc] initWithWidth:width height:height refreshRate:rate];
        CGVirtualDisplayMode *mFallback = [[Mod alloc] initWithWidth:1280 height:720 refreshRate:60.0];
        CGVirtualDisplaySettings *settings = [[Set alloc] init];
        settings.hiDPI = 0;
        settings.modes = @[mPrimary, mFallback];
        if ([vd applySettings:settings] && vd.displayID != 0) {
            pumpRunLoop(1.0);
            return vd;
        }
        vd = nil;
        pumpRunLoop(0.35);
    }
    return nil;
}

static void captureBaselineDisplayState(void) {
    gBaselineIDs = activeDisplayIDs();
    gOrigMain = CGMainDisplayID();
    gOrigBounds = [NSMutableDictionary dictionary];
    for (NSNumber *n in gBaselineIDs) {
        gOrigBounds[n] = [NSValue valueWithRect:CGDisplayBounds(n.unsignedIntValue)];
    }
}

static BOOL restoreBaselineOrigins(void) {
    if (gBaselineIDs.count == 0 || gOrigBounds == nil) return YES;
    CGDisplayConfigRef rcfg = NULL;
    if (CGBeginDisplayConfiguration(&rcfg) == kCGErrorSuccess) {
        for (NSNumber *n in gBaselineIDs) {
            NSValue *bv = gOrigBounds[n];
            if (!bv) continue;
            CGRect b = bv.rectValue;
            CGConfigureDisplayOrigin(rcfg, n.unsignedIntValue, (int32_t)b.origin.x, (int32_t)b.origin.y);
        }
        CGCompleteDisplayConfiguration(rcfg, kCGConfigureForSession);
    }
    BOOL restored = NO;
    NSValue *mainVal = gOrigBounds[@(gOrigMain)];
    CGRect mainBase = mainVal ? mainVal.rectValue : CGRectZero;
    for (int i = 0; i < 30 && !restored; i++) {
        pumpRunLoop(0.1);
        CGRect now = CGDisplayBounds(gOrigMain);
        restored = CGDisplayIsMain(gOrigMain)
            && fabs(now.origin.x - mainBase.origin.x) < 0.5
            && fabs(now.origin.y - mainBase.origin.y) < 0.5;
    }
    return restored;
}

static BOOL switchPrimaryTo(CGDirectDisplayID vid) {
    if (gBaselineIDs == nil) captureBaselineDisplayState();
    CGRect vb = CGDisplayBounds(vid);
    CGDisplayConfigRef cfg = NULL;
    if (CGBeginDisplayConfiguration(&cfg) != kCGErrorSuccess) return NO;
    CGConfigureDisplayOrigin(cfg, vid, 0, 0);
    int32_t nextX = (int32_t)MAX(vb.size.width, 1);
    if (gOrigMain != 0 && gOrigMain != vid) {
        NSValue *ov = gOrigBounds ? gOrigBounds[@(gOrigMain)] : nil;
        CGConfigureDisplayOrigin(cfg, gOrigMain, nextX, 0);
        if (ov) nextX += (int32_t)ov.rectValue.size.width;
    }
    for (NSNumber *n in gBaselineIDs ?: @[]) {
        CGDirectDisplayID d = n.unsignedIntValue;
        if (d == vid || d == gOrigMain) continue;
        NSValue *ov = gOrigBounds[n];
        CGConfigureDisplayOrigin(cfg, d, nextX, 0);
        if (ov) nextX += (int32_t)ov.rectValue.size.width;
    }
    CGCompleteDisplayConfiguration(cfg, kCGConfigureForSession);
    BOOL switched = NO;
    for (int i = 0; i < 30 && !switched; i++) {
        pumpRunLoop(0.1);
        switched = CGDisplayIsMain(vid);
    }
    return switched;
}

static void resetBaselineState(void) {
    gBaselineIDs = nil;
    gOrigBounds = nil;
    gOrigMain = 0;
}

static void daemonShutdown(void) {
    if (gDaemonShutdown) return;
    gDaemonShutdown = YES;
    if (gVDPrimary) {
        restoreBaselineOrigins();
        gVDPrimary = NO;
    }
    if (gDaemonVD) {
        gDaemonVD = nil;
        pumpRunLoop(0.8);
    }
    resetBaselineState();
}

static CGVirtualDisplay *createVirtualDisplay(unsigned int width, unsigned int height, NSString *name) {
    static unsigned int serial = 0x56534352;
    serial += 1;
    return createVirtualDisplayWithSerial(width, height, name, serial, 60.0);
}

static CGVirtualDisplay *createVirtualDisplayWithRefresh(unsigned int width, unsigned int height, NSString *name, double refreshRate) {
    static unsigned int serial = 0x56534352;
    serial += 1;
    return createVirtualDisplayWithSerial(width, height, name, serial, refreshRate);
}

static int cmdProbe(void) {
    BOOL classesOK = (NSClassFromString(@"CGVirtualDisplay") &&
                      NSClassFromString(@"CGVirtualDisplayDescriptor") &&
                      NSClassFromString(@"CGVirtualDisplaySettings") &&
                      NSClassFromString(@"CGVirtualDisplayMode"));
    BOOL hasCreateImage = (dlsym(RTLD_DEFAULT, "CGDisplayCreateImage") != NULL);
    BOOL hasSetDisplayConfig = (dlsym(RTLD_DEFAULT, "CGSSetDisplayConfig") != NULL);
    BOOL screenCapturePreflight = CGPreflightScreenCaptureAccess();

    writeJSON(@{
        @"ok": @YES,
        @"virtual_display_classes": @(classesOK),
        @"cg_display_create_image": @(hasCreateImage),
        @"cgs_set_display_config": @(hasSetDisplayConfig),
        @"screen_capture_permission": @(screenCapturePreflight),
        @"active_displays": describeActiveDisplays(),
        @"status": (classesOK && hasCreateImage && screenCapturePreflight) ? @"available"
                  : (!screenCapturePreflight ? @"permission_required" : @"unsupported"),
    });
    return 0;
}

static int cmdCapture(NSString *outPath, BOOL useVirtual) {
    if (!CGPreflightScreenCaptureAccess()) {
        writeJSON(@{@"ok": @NO, @"status": @"permission_required", @"error": @"Screen Recording TCC permission not granted"});
        return 2;
    }
    CGDisplayCreateImageFn fn = (CGDisplayCreateImageFn)dlsym(RTLD_DEFAULT, "CGDisplayCreateImage");
    if (!fn) {
        writeJSON(@{@"ok": @NO, @"status": @"unsupported", @"error": @"CGDisplayCreateImage symbol unavailable"});
        return 3;
    }

    CGVirtualDisplay *vd = nil;
    CGDirectDisplayID targetID = CGMainDisplayID();
    if (useVirtual) {
        vd = createVirtualDisplay(1920, 1080, @"VirtualScreen-Capture");
        if (!vd) {
            writeJSON(@{@"ok": @NO, @"status": @"unsupported", @"error": @"failed to create CGVirtualDisplay"});
            return 3;
        }
        targetID = vd.displayID;
    }

    CGImageRef img = fn(targetID);
    BOOL saved = saveCGImagePNG(img, outPath);
    size_t w = img ? CGImageGetWidth(img) : 0;
    size_t h = img ? CGImageGetHeight(img) : 0;
    if (img) CGImageRelease(img);
    if (vd) {
        vd = nil;
        pumpRunLoop(0.8);
    }
    if (!saved) {
        writeJSON(@{@"ok": @NO, @"status": @"error", @"error": @"failed to capture or write PNG"});
        return 1;
    }
    writeJSON(@{@"ok": @YES, @"status": @"ok", @"display_id": @(targetID), @"virtual": @(useVirtual), @"width": @(w), @"height": @(h), @"path": outPath});
    return 0;
}

static int cmdDemoSwitch(void) {
    NSArray<NSNumber *> *baselineIDs = activeDisplayIDs();
    CGDirectDisplayID origMain = CGMainDisplayID();
    NSMutableDictionary<NSNumber *, NSValue *> *origBounds = [NSMutableDictionary dictionary];
    for (NSNumber *n in baselineIDs) {
        origBounds[n] = [NSValue valueWithRect:CGDisplayBounds(n.unsignedIntValue)];
    }

    CGVirtualDisplay *vd = createVirtualDisplay(1920, 1080, @"VirtualScreen-Switch");
    if (!vd) {
        writeJSON(@{@"ok": @NO, @"status": @"unsupported", @"error": @"CGVirtualDisplay creation failed"});
        return 3;
    }
    CGDirectDisplayID vid = vd.displayID;
    BOOL switched = NO;
    CGDisplayConfigRef cfg = NULL;
    if (CGBeginDisplayConfiguration(&cfg) == kCGErrorSuccess) {
        CGConfigureDisplayOrigin(cfg, vid, 0, 0);
        int32_t nextX = 1920;
        if (origBounds[@(origMain)]) {
            CGConfigureDisplayOrigin(cfg, origMain, nextX, 0);
            nextX += (int32_t)origBounds[@(origMain)].rectValue.size.width;
        }
        for (NSNumber *n in baselineIDs) {
            CGDirectDisplayID d = n.unsignedIntValue;
            if (d == origMain) continue;
            CGConfigureDisplayOrigin(cfg, d, nextX, 0);
            nextX += (int32_t)origBounds[n].rectValue.size.width;
        }
        CGCompleteDisplayConfiguration(cfg, kCGConfigureForSession);
        for (int i = 0; i < 30 && !switched; i++) {
            pumpRunLoop(0.1);
            switched = CGDisplayIsMain(vid);
        }
    }

    // Restore: drop virtual display first, then restore original origins
    vd = nil;
    pumpRunLoop(1.0);
    CGDisplayConfigRef rcfg = NULL;
    if (CGBeginDisplayConfiguration(&rcfg) == kCGErrorSuccess) {
        for (NSNumber *n in baselineIDs) {
            CGRect b = origBounds[n].rectValue;
            CGConfigureDisplayOrigin(rcfg, n.unsignedIntValue, (int32_t)b.origin.x, (int32_t)b.origin.y);
        }
        CGCompleteDisplayConfiguration(rcfg, kCGConfigureForSession);
    }
    BOOL restored = NO;
    for (int i = 0; i < 30 && !restored; i++) {
        pumpRunLoop(0.1);
        CGRect now = CGDisplayBounds(origMain);
        CGRect base = origBounds[@(origMain)].rectValue;
        restored = CGDisplayIsMain(origMain) && fabs(now.origin.x - base.origin.x) < 0.5 && fabs(now.origin.y - base.origin.y) < 0.5;
    }

    writeJSON(@{
        @"ok": @(switched && restored),
        @"status": (switched && restored) ? @"ok" : @"error",
        @"virtual_display_id": @(vid),
        @"switched_to_primary": @(switched),
        @"baseline_restored": @(restored),
    });
    return (switched && restored) ? 0 : 1;
}

static void daemonRespond(NSString *reqId, NSDictionary *body) {
    NSMutableDictionary *out = [body mutableCopy] ?: [NSMutableDictionary dictionary];
    if (reqId.length) out[@"id"] = reqId;
    writeJSON(out);
}

static NSDictionary *daemonStatusPayload(void) {
    NSMutableDictionary *out = [@{
        @"ok": @YES,
        @"status": @"ok",
        @"screen_capture_permission": @(CGPreflightScreenCaptureAccess()),
        @"active_displays": describeActiveDisplays(),
        @"is_primary": @(gDaemonVD != nil && gVDPrimary),
        @"virtual_display_id": gDaemonVD ? @(gDaemonVD.displayID) : [NSNull null],
        @"virtual_display_active": @(gDaemonVD ? (BOOL)CGDisplayIsActive(gDaemonVD.displayID) : NO),
    } mutableCopy];
    return out;
}

static void handleDaemonCommand(NSDictionary *req) {
    if (req[@"_invalid"]) {
        daemonRespond(@"", @{@"ok": @NO, @"status": @"error", @"error": req[@"_invalid"]});
        return;
    }
    NSString *reqId = [req[@"id"] isKindOfClass:[NSString class]] ? req[@"id"] : @"";
    NSString *cmd = [req[@"cmd"] isKindOfClass:[NSString class]] ? req[@"cmd"] : @"";

    if ([cmd isEqualToString:@"status"]) {
        daemonRespond(reqId, daemonStatusPayload());
        return;
    }

    if ([cmd isEqualToString:@"create"]) {
        if (gDaemonVD) {
            daemonRespond(reqId, @{
                @"ok": @YES,
                @"status": @"ok",
                @"display_id": @(gDaemonVD.displayID),
                @"width": @(CGDisplayBounds(gDaemonVD.displayID).size.width),
                @"height": @(CGDisplayBounds(gDaemonVD.displayID).size.height),
                @"already_existed": @YES,
            });
            return;
        }
        unsigned int width = [req[@"width"] respondsToSelector:@selector(unsignedIntValue)] ? [req[@"width"] unsignedIntValue] : 1920;
        unsigned int height = [req[@"height"] respondsToSelector:@selector(unsignedIntValue)] ? [req[@"height"] unsignedIntValue] : 1080;
        if (width < 640) width = 640;
        if (height < 480) height = 480;
        NSString *name = [req[@"name"] isKindOfClass:[NSString class]] ? req[@"name"] : @"VirtualScreen";
        double refresh = [req[@"refresh"] respondsToSelector:@selector(doubleValue)] ? [req[@"refresh"] doubleValue] : 60.0;
        CGVirtualDisplay *vd = createVirtualDisplayWithRefresh(width, height, name, refresh);
        if (!vd) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"unsupported", @"error": @"CGVirtualDisplay creation failed"});
            return;
        }
        gDaemonVD = vd;
        pumpRunLoop(0.3);
        daemonRespond(reqId, @{
            @"ok": @YES,
            @"status": @"ok",
            @"display_id": @(gDaemonVD.displayID),
            @"width": @(width),
            @"height": @(height),
            @"refresh": @(refresh),
            @"active": @((BOOL)CGDisplayIsActive(gDaemonVD.displayID)),
            @"already_existed": @NO,
        });
        return;
    }

    if ([cmd isEqualToString:@"set_primary"]) {
        if (!gDaemonVD) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"error", @"error": @"no virtual display created"});
            return;
        }
        if (gVDPrimary && CGDisplayIsMain(gDaemonVD.displayID)) {
            daemonRespond(reqId, @{@"ok": @YES, @"status": @"ok", @"display_id": @(gDaemonVD.displayID), @"is_primary": @YES});
            return;
        }
        CGDirectDisplayID vid = gDaemonVD.displayID;
        BOOL switched = switchPrimaryTo(vid);
        if (switched) gVDPrimary = YES;
        daemonRespond(reqId, @{
            @"ok": @(switched),
            @"status": switched ? @"ok" : @"error",
            @"display_id": @(vid),
            @"is_primary": @(switched),
            @"error": switched ? [NSNull null] : @"failed to switch primary display",
        });
        return;
    }

    if ([cmd isEqualToString:@"restore_primary"]) {
        BOOL restored = YES;
        if (gVDPrimary) {
            restored = restoreBaselineOrigins();
            gVDPrimary = NO;
        }
        daemonRespond(reqId, @{
            @"ok": @(restored),
            @"status": restored ? @"ok" : @"error",
            @"is_primary": @NO,
            @"baseline_restored": @(restored),
        });
        return;
    }

    if ([cmd isEqualToString:@"capture"]) {
        NSString *path = [req[@"path"] isKindOfClass:[NSString class]] ? req[@"path"] : @"";
        if (!path.length) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"error", @"error": @"capture requires path"});
            return;
        }
        if (!CGPreflightScreenCaptureAccess()) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"permission_required", @"error": @"Screen Recording TCC permission not granted"});
            return;
        }
        CGDisplayCreateImageFn fn = (CGDisplayCreateImageFn)dlsym(RTLD_DEFAULT, "CGDisplayCreateImage");
        if (!fn) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"unsupported", @"error": @"CGDisplayCreateImage symbol unavailable"});
            return;
        }
        NSString *displayMode = [req[@"display"] isKindOfClass:[NSString class]] ? req[@"display"] : @"virtual";
        BOOL useVirtual = ![displayMode isEqualToString:@"main"];
        CGDirectDisplayID targetID = CGMainDisplayID();
        if (useVirtual) {
            if (!gDaemonVD) {
                daemonRespond(reqId, @{@"ok": @NO, @"status": @"error", @"error": @"no virtual display created"});
                return;
            }
            targetID = gDaemonVD.displayID;
        }
        CGImageRef img = fn(targetID);
        if (!img) {
            daemonRespond(reqId, @{@"ok": @NO, @"status": @"error", @"display_id": @(targetID), @"error": @"CGDisplayCreateImage returned NULL for display"});
            return;
        }
        BOOL saved = saveCGImagePNG(img, path);
        NSString *thumbPath = [req[@"thumb"] isKindOfClass:[NSString class]] ? req[@"thumb"] : @"";
        BOOL thumbSaved = thumbPath.length ? saveGrayThumb(img, thumbPath, 320, 180) : NO;
        size_t w = CGImageGetWidth(img);
        size_t h = CGImageGetHeight(img);
        CGImageRelease(img);
        NSMutableDictionary *out = [@{
            @"ok": @(saved),
            @"status": saved ? @"ok" : @"error",
            @"display_id": @(targetID),
            @"virtual": @(useVirtual),
            @"width": @(w),
            @"height": @(h),
            @"path": path,
            @"thumb_saved": @(thumbSaved),
            @"error": saved ? [NSNull null] : @"failed to write PNG",
        } mutableCopy];
        if (thumbSaved) {
            out[@"thumb_path"] = thumbPath;
            out[@"thumb_width"] = @(320);
            out[@"thumb_height"] = @(180);
        }
        daemonRespond(reqId, out);
        return;
    }

    if ([cmd isEqualToString:@"release"]) {
        BOOL restored = YES;
        if (gVDPrimary) {
            restored = restoreBaselineOrigins();
            gVDPrimary = NO;
        }
        BOOL released = NO;
        if (gDaemonVD) {
            gDaemonVD = nil;
            pumpRunLoop(0.8);
            released = YES;
        }
        resetBaselineState();
        daemonRespond(reqId, @{
            @"ok": @(restored),
            @"status": restored ? @"ok" : @"error",
            @"released": @(released),
            @"baseline_restored": @(restored),
            @"is_primary": @NO,
        });
        return;
    }

    if ([cmd isEqualToString:@"quit"]) {
        daemonShutdown();
        daemonRespond(reqId, @{@"ok": @YES, @"status": @"ok", @"shutdown": @YES});
        exit(0);
    }

    daemonRespond(reqId, @{@"ok": @NO, @"status": @"error", @"error": [NSString stringWithFormat:@"unknown cmd: %@", cmd]});
}

static int runDaemon(void) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    signal(SIGINT, SIG_IGN);
    signal(SIGTERM, SIG_IGN);
    gSigIntSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(gSigIntSrc, ^{
        daemonShutdown();
        exit(0);
    });
    dispatch_resume(gSigIntSrc);
    gSigTermSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(gSigTermSrc, ^{
        daemonShutdown();
        exit(0);
    });
    dispatch_resume(gSigTermSrc);

    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        char *line = NULL;
        size_t cap = 0;
        ssize_t n = 0;
        while ((n = getline(&line, &cap, stdin)) > 0) {
            NSString *s = [[NSString alloc] initWithBytes:line length:(NSUInteger)n encoding:NSUTF8StringEncoding];
            if (!s) continue;
            NSData *data = [s dataUsingEncoding:NSUTF8StringEncoding];
            NSError *err = nil;
            id obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:&err];
            NSDictionary *req = nil;
            if ([obj isKindOfClass:[NSDictionary class]]) {
                req = (NSDictionary *)obj;
            } else {
                req = @{@"_invalid": (err.localizedDescription ?: @"invalid json")};
            }
            dispatch_async(dispatch_get_main_queue(), ^{
                handleDaemonCommand(req);
            });
        }
        free(line);
        dispatch_async(dispatch_get_main_queue(), ^{
            daemonShutdown();
            exit(0);
        });
    });

    [[NSRunLoop currentRunLoop] run];
    return 0;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2 || strcmp(argv[1], "--probe") == 0) {
            return cmdProbe();
        }
        if (strcmp(argv[1], "--capture-virtual") == 0 && argc >= 3) {
            return cmdCapture([NSString stringWithUTF8String:argv[2]], YES);
        }
        if (strcmp(argv[1], "--capture-main") == 0 && argc >= 3) {
            return cmdCapture([NSString stringWithUTF8String:argv[2]], NO);
        }
        if (strcmp(argv[1], "--demo-switch") == 0) {
            return cmdDemoSwitch();
        }
        if (strcmp(argv[1], "--daemon") == 0) {
            return runDaemon();
        }
        fprintf(stderr, "usage: %s [--probe | --capture-virtual <png> | --capture-main <png> | --demo-switch | --daemon]\n", argv[0]);
        return 64;
    }
}
