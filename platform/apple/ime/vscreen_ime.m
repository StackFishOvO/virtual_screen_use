// vscreen_ime.m — Production Apple Carbon TIS input source adapter (Apple built-in Wubi SCIM.WBX)
// Modes:
//   --status               Report current input source & built-in Wubi availability (JSON)
//   --switch-wubi          Enable (if needed) and switch to com.apple.inputmethod.SCIM.WBX
//   --restore <source_id>  Switch back to specified input source ID
//   --selftest             Enable -> select Wubi -> verify -> restore original & enable state
// Compile:
//   clang -fobjc-arc -O2 -framework Foundation -framework Carbon -framework AppKit vscreen_ime.m -o vscreen_ime

#import <Foundation/Foundation.h>
#import <Carbon/Carbon.h>
#include <unistd.h>

static NSString *const kBuiltinWubiID = @"com.apple.inputmethod.SCIM.WBX";

static void emitJSON(NSDictionary *obj) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    if (!data) return;
    printf("%s\n", [[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] UTF8String]);
    fflush(stdout);
}

static NSString *propString(TISInputSourceRef src, CFStringRef key) {
    if (!src) return @"";
    CFTypeRef v = TISGetInputSourceProperty(src, key);
    if (!v) return @"";
    if (CFGetTypeID(v) == CFStringGetTypeID()) return (__bridge NSString *)v;
    return @"";
}

static BOOL propBool(TISInputSourceRef src, CFStringRef key) {
    if (!src) return NO;
    CFTypeRef v = TISGetInputSourceProperty(src, key);
    if (!v) return NO;
    if (CFGetTypeID(v) == CFBooleanGetTypeID()) return CFBooleanGetValue((CFBooleanRef)v);
    return NO;
}

static NSString *currentSourceID(void) {
    TISInputSourceRef cur = TISCopyCurrentKeyboardInputSource();
    if (!cur) return @"";
    NSString *sid = propString(cur, kTISPropertyInputSourceID);
    CFRelease(cur);
    return sid ?: @"";
}

static TISInputSourceRef copySourceByID(NSString *sourceID) {
    NSDictionary *filter = @{ (__bridge NSString *)kTISPropertyInputSourceID: sourceID };
    CFArrayRef list = TISCreateInputSourceList((__bridge CFDictionaryRef)filter, true);
    TISInputSourceRef out = NULL;
    if (list && CFArrayGetCount(list) > 0) {
        out = (TISInputSourceRef)CFArrayGetValueAtIndex(list, 0);
        CFRetain(out);
    }
    if (list) CFRelease(list);
    return out;
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *mode = argc > 1 ? [NSString stringWithUTF8String:argv[1]] : @"--status";
        NSString *origID = currentSourceID();
        TISInputSourceRef wbx = copySourceByID(kBuiltinWubiID);
        BOOL wubiInstalled = (wbx != NULL);
        BOOL wubiEnabled = wubiInstalled ? propBool(wbx, kTISPropertyInputSourceIsEnabled) : NO;

        if ([mode isEqualToString:@"--status"]) {
            if (wbx) CFRelease(wbx);
            emitJSON(@{
                @"ok": @YES,
                @"status": wubiInstalled ? @"available" : @"unsupported",
                @"current_source_id": origID,
                @"wubi_source_id": kBuiltinWubiID,
                @"wubi_installed": @(wubiInstalled),
                @"wubi_enabled": @(wubiEnabled),
            });
            return 0;
        }

        if ([mode isEqualToString:@"--switch-wubi"]) {
            if (!wbx) {
                emitJSON(@{@"ok": @NO, @"status": @"unsupported", @"error": @"com.apple.inputmethod.SCIM.WBX not found"});
                return 3;
            }
            if (!wubiEnabled) {
                TISEnableInputSource(wbx);
                usleep(250 * 1000);
            }
            OSStatus st = TISSelectInputSource(wbx);
            usleep(350 * 1000);
            NSString *nowID = currentSourceID();
            BOOL ok = (st == noErr && [nowID isEqualToString:kBuiltinWubiID]);
            CFRelease(wbx);
            emitJSON(@{
                @"ok": @(ok),
                @"status": ok ? @"ok" : @"error",
                @"previous_source_id": origID,
                @"current_source_id": nowID,
                @"was_enabled": @(wubiEnabled),
            });
            return ok ? 0 : 1;
        }

        if ([mode isEqualToString:@"--restore"] && argc >= 3) {
            if (wbx) CFRelease(wbx);
            NSString *targetID = [NSString stringWithUTF8String:argv[2]];
            TISInputSourceRef src = copySourceByID(targetID);
            if (!src) {
                emitJSON(@{@"ok": @NO, @"status": @"error", @"error": @"source not found", @"target_id": targetID});
                return 1;
            }
            OSStatus st = TISSelectInputSource(src);
            usleep(350 * 1000);
            NSString *nowID = currentSourceID();
            CFRelease(src);
            BOOL ok = (st == noErr && [nowID isEqualToString:targetID]);
            emitJSON(@{@"ok": @(ok), @"status": ok ? @"ok" : @"error", @"current_source_id": nowID});
            return ok ? 0 : 1;
        }

        if ([mode isEqualToString:@"--selftest"]) {
            if (!wbx) {
                emitJSON(@{@"ok": @NO, @"status": @"unsupported", @"error": @"SCIM.WBX missing"});
                return 3;
            }
            BOOL enabledByUs = NO;
            if (!wubiEnabled) {
                enabledByUs = (TISEnableInputSource(wbx) == noErr);
                usleep(250 * 1000);
            }
            OSStatus selStatus = TISSelectInputSource(wbx);
            usleep(400 * 1000);
            NSString *switchedID = currentSourceID();
            BOOL switchedOK = (selStatus == noErr && [switchedID isEqualToString:kBuiltinWubiID]);

            TISInputSourceRef origSrc = copySourceByID(origID);
            OSStatus resStatus = origSrc ? TISSelectInputSource(origSrc) : -1;
            usleep(400 * 1000);
            NSString *restoredID = currentSourceID();
            BOOL restoredOK = (resStatus == noErr && [restoredID isEqualToString:origID]);
            if (origSrc) CFRelease(origSrc);
            if (enabledByUs) {
                TISDisableInputSource(wbx);
                usleep(200 * 1000);
            }
            CFRelease(wbx);
            BOOL ok = switchedOK && restoredOK;
            emitJSON(@{
                @"ok": @(ok),
                @"status": ok ? @"ok" : @"error",
                @"switched_to_wubi": @(switchedOK),
                @"restored_original": @(restoredOK),
                @"original_source_id": origID,
            });
            return ok ? 0 : 1;
        }

        if (wbx) CFRelease(wbx);
        fprintf(stderr, "usage: %s [--status | --switch-wubi | --restore <id> | --selftest]\n", argv[0]);
        return 64;
    }
}
