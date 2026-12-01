import 'dart:async';
import 'dart:js_interop';
import 'dart:js_interop_unsafe';

@JS('window')
external JSObject get _win;

/// Web implementation of Speech Recognition (Speech-to-Text) and Speech Synthesis (Text-to-Speech)
/// migrated to Dart 3 `dart:js_interop` for zero deprecated browser bindings and Wasm readiness.
class VoiceIo {
  VoiceIo({
    required this.onTranscript,
    required this.onListeningChanged,
    required this.onSpeakingChanged,
    required this.onError,
  }) {
    _initRecognition();
  }

  final void Function(String text, bool isFinal) onTranscript;
  final void Function(bool isListening) onListeningChanged;
  final void Function(bool isSpeaking) onSpeakingChanged;
  final void Function(String error) onError;

  JSObject? _recognition;
  bool _isListening = false;

  bool get isSupported => _recognition != null;

  void _initRecognition() {
    try {
      final JSAny? ctorAny = _win.getProperty<JSAny?>('SpeechRecognition'.toJS) ??
          _win.getProperty<JSAny?>('webkitSpeechRecognition'.toJS);
      if (ctorAny == null || ctorAny.isUndefinedOrNull) return;
      final JSFunction ctor = ctorAny as JSFunction;
      final JSObject rec = ctor.callAsConstructor<JSObject>();
      rec.setProperty('continuous'.toJS, false.toJS);
      rec.setProperty('interimResults'.toJS, true.toJS);
      rec.setProperty('lang'.toJS, 'en-US'.toJS);

      rec.setProperty(
        'onstart'.toJS,
        ((JSAny? _) {
          _isListening = true;
          onListeningChanged(true);
        }).toJS,
      );

      rec.setProperty(
        'onend'.toJS,
        ((JSAny? _) {
          _isListening = false;
          onListeningChanged(false);
        }).toJS,
      );

      rec.setProperty(
        'onerror'.toJS,
        ((JSObject event) {
          _isListening = false;
          onListeningChanged(false);
          final JSAny? errVal = event.getProperty<JSAny?>('error'.toJS);
          final String err =
              (errVal != null && !errVal.isUndefinedOrNull) ? errVal.dartify().toString() : 'unknown';
          if (err != 'no-speech' && err != 'aborted') {
            onError('Microphone error ($err). Check browser mic permissions.');
          }
        }).toJS,
      );

      rec.setProperty(
        'onresult'.toJS,
        ((JSObject event) {
          try {
            final JSAny? resultsAny = event.getProperty<JSAny?>('results'.toJS);
            if (resultsAny == null || resultsAny.isUndefinedOrNull) return;
            final JSObject results = resultsAny as JSObject;
            final int length =
                (results.getProperty<JSNumber?>('length'.toJS)?.toDartDouble ?? 0).toInt();
            String combined = '';
            bool isFinal = false;
            for (int i = 0; i < length; i++) {
              final JSAny? resAny = results.getProperty<JSAny?>(i.toJS);
              if (resAny == null || resAny.isUndefinedOrNull) continue;
              final JSObject res = resAny as JSObject;
              final JSAny? altAny = res.getProperty<JSAny?>(0.toJS);
              if (altAny != null && !altAny.isUndefinedOrNull) {
                final JSObject alt = altAny as JSObject;
                final String transcript =
                    alt.getProperty<JSString?>('transcript'.toJS)?.toDart ?? '';
                combined += transcript;
              }
              if (res.getProperty<JSBoolean?>('isFinal'.toJS)?.toDart ?? false) {
                isFinal = true;
              }
            }
            if (combined.trim().isNotEmpty) {
              onTranscript(combined.trim(), isFinal);
            }
          } catch (_) {}
        }).toJS,
      );

      _recognition = rec;
    } catch (_) {
      _recognition = null;
    }
  }

  void startListening() {
    stopSpeaking();
    if (_recognition == null) {
      _initRecognition();
    }
    if (_recognition == null) {
      onError(
        'Speech recognition is not supported in this browser tab. Use the quick voice prompt chips or type below.',
      );
      return;
    }
    try {
      if (_isListening) {
        _recognition!.callMethodVarArgs<JSAny?>('stop'.toJS);
      } else {
        _recognition!.callMethodVarArgs<JSAny?>('start'.toJS);
      }
    } catch (e) {
      onError('Could not start microphone: $e');
    }
  }

  void stopListening() {
    if (_recognition != null && _isListening) {
      try {
        _recognition!.callMethodVarArgs<JSAny?>('stop'.toJS);
      } catch (_) {}
    }
    _isListening = false;
    onListeningChanged(false);
  }

  Future<void> speak(String text, {bool muted = false}) async {
    if (muted || text.trim().isEmpty) return;
    try {
      final JSAny? synthAny = _win.getProperty<JSAny?>('speechSynthesis'.toJS);
      final JSAny? uttCtorAny = _win.getProperty<JSAny?>('SpeechSynthesisUtterance'.toJS);
      if (synthAny == null ||
          synthAny.isUndefinedOrNull ||
          uttCtorAny == null ||
          uttCtorAny.isUndefinedOrNull) {
        return;
      }
      final JSObject synth = synthAny as JSObject;
      synth.callMethodVarArgs<JSAny?>('cancel'.toJS);

      final JSFunction uttCtor = uttCtorAny as JSFunction;
      final JSObject utterance = uttCtor.callAsConstructor<JSObject>(text.toJS);
      utterance.setProperty('lang'.toJS, 'en-US'.toJS);
      utterance.setProperty('rate'.toJS, 1.02.toJS);
      utterance.setProperty('pitch'.toJS, 0.96.toJS);

      final JSAny? voicesAny = synth.callMethodVarArgs<JSAny?>('getVoices'.toJS);
      if (voicesAny != null && !voicesAny.isUndefinedOrNull) {
        final JSObject voices = voicesAny as JSObject;
        final int vLen =
            (voices.getProperty<JSNumber?>('length'.toJS)?.toDartDouble ?? 0).toInt();
        for (int i = 0; i < vLen; i++) {
          final JSAny? vAny = voices.getProperty<JSAny?>(i.toJS);
          if (vAny == null || vAny.isUndefinedOrNull) continue;
          final JSObject v = vAny as JSObject;
          final String name =
              (v.getProperty<JSString?>('name'.toJS)?.toDart ?? '').toLowerCase();
          if (name.contains('natural') ||
              name.contains('google uk english male') ||
              name.contains('google us english') ||
              name.contains('siri')) {
            utterance.setProperty('voice'.toJS, v);
            break;
          }
        }
      }

      utterance.setProperty('onstart'.toJS, ((JSAny? _) => onSpeakingChanged(true)).toJS);
      utterance.setProperty('onend'.toJS, ((JSAny? _) => onSpeakingChanged(false)).toJS);
      utterance.setProperty('onerror'.toJS, ((JSAny? _) => onSpeakingChanged(false)).toJS);

      synth.callMethodVarArgs<JSAny?>('speak'.toJS, <JSAny?>[utterance]);
    } catch (_) {
      onSpeakingChanged(false);
    }
  }

  void stopSpeaking() {
    try {
      final JSAny? synthAny = _win.getProperty<JSAny?>('speechSynthesis'.toJS);
      if (synthAny != null && !synthAny.isUndefinedOrNull) {
        (synthAny as JSObject).callMethodVarArgs<JSAny?>('cancel'.toJS);
      }
    } catch (_) {}
    onSpeakingChanged(false);
  }

  void dispose() {
    stopListening();
    stopSpeaking();
  }
}
