import 'dart:async';
import 'dart:js_interop';
import 'dart:js_interop_unsafe';

@JS('window')
external JSObject get _win;

class PwaInstallBridge {
  PwaInstallBridge({this.onStateChanged}) {
    _listener = ((JSAny? _) {
      onStateChanged?.call();
    }).toJS;
    _win.callMethodVarArgs<JSAny?>(
      'addEventListener'.toJS,
      <JSAny?>['barogroove-pwa-installable'.toJS, _listener],
    );
    _win.callMethodVarArgs<JSAny?>(
      'addEventListener'.toJS,
      <JSAny?>['barogroove-pwa-installed'.toJS, _listener],
    );
  }

  final void Function()? onStateChanged;
  late final JSFunction _listener;

  bool get isInstallable {
    try {
      final JSAny? res =
          _win.callMethodVarArgs<JSAny?>('isBarogroovePwaInstallable'.toJS);
      return (res as JSBoolean?)?.toDart ?? false;
    } catch (_) {
      return false;
    }
  }

  bool get isStandalone {
    try {
      final JSAny? res =
          _win.callMethodVarArgs<JSAny?>('isBarogrooveStandalone'.toJS);
      return (res as JSBoolean?)?.toDart ?? false;
    } catch (_) {
      return false;
    }
  }

  bool get isIosSafari {
    try {
      final JSObject? nav = _win.getProperty<JSObject?>('navigator'.toJS);
      final String ua =
          (nav?.getProperty<JSString?>('userAgent'.toJS)?.toDart ?? '').toLowerCase();
      final bool isIos =
          ua.contains('iphone') || ua.contains('ipad') || ua.contains('ipod');
      return isIos && !isStandalone;
    } catch (_) {
      return false;
    }
  }

  Future<String> triggerInstall() async {
    try {
      final JSAny? promiseAny =
          _win.callMethodVarArgs<JSAny?>('triggerBarogroovePwaInstall'.toJS);
      if (promiseAny != null && !promiseAny.isUndefinedOrNull) {
        final JSAny? result = await (promiseAny as JSPromise<JSAny?>)
            .toDart
            .timeout(const Duration(seconds: 30));
        return result?.dartify()?.toString() ?? 'dismissed';
      }
      return 'unavailable';
    } on TimeoutException {
      return 'timeout';
    } catch (_) {
      return 'error';
    }
  }

  void dispose() {
    try {
      _win.callMethodVarArgs<JSAny?>(
        'removeEventListener'.toJS,
        <JSAny?>['barogroove-pwa-installable'.toJS, _listener],
      );
      _win.callMethodVarArgs<JSAny?>(
        'removeEventListener'.toJS,
        <JSAny?>['barogroove-pwa-installed'.toJS, _listener],
      );
    } catch (_) {}
  }
}
