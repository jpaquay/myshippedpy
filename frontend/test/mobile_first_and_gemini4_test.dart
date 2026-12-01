import 'package:barogroove/api/models.dart';
import 'package:barogroove/app_theme.dart';
import 'package:barogroove/screens/dataviz/dataviz_conversation.dart';
import 'package:barogroove/screens/dataviz/dataviz_qna_transport.dart';
import 'package:barogroove/screens/dataviz/dataviz_question_entry.dart';
import 'package:barogroove/screens/dataviz_screen.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  group('Gemini 4 Hydrogen & Neon models + thinking telemetry', () {
    test('TokenUsageModel parses thoughtsTokenCount and cachedContentTokenCount', () {
      final TokenUsageModel usage = TokenUsageModel.fromJson(<String, dynamic>{
        'promptTokenCount': 640,
        'candidatesTokenCount': 120,
        'thoughtsTokenCount': 180,
        'cachedContentTokenCount': 512,
      });
      expect(usage.promptTokens, 640);
      expect(usage.candidateTokens, 120);
      expect(usage.thoughtsTokens, 180);
      expect(usage.cachedTokens, 512);
      expect(usage.totalTokens, 940);
    });

    test('TrajectoryRecordModel defaults to gemini-4-hydrogen and parses thinkingLevel', () {
      final TrajectoryRecordModel traj = TrajectoryRecordModel.fromJson(<String, dynamic>{
        'trajectory_id': 'traj_g4_01',
        'surface': 'dataviz',
        'requested_model': 'gemini-4-neon',
        'resolved_model': 'gemini-4-hydrogen',
        'thinking_level': 'medium',
        'token_usage': <String, dynamic>{
          'prompt_tokens': 300,
          'candidate_tokens': 90,
          'thoughts_tokens': 70,
          'total_tokens': 460,
        },
      });
      expect(traj.requestedModel, 'gemini-4-neon');
      expect(traj.resolvedModel, 'gemini-4-hydrogen');
      expect(traj.thinkingLevel, 'medium');
      expect(traj.tokens.thoughtsTokens, 70);
    });

    test('DataVizQnAResponseModel defaults to gemini-4-neon and formats badge', () {
      final DataVizQnAResponseModel m = DataVizQnAResponseModel.fromJson(<String, dynamic>{
        'answer_text': 'Petrichor leads at 24%.',
        'spoken_summary': 'Petrichor leads.',
        'highlight_section': 'weather_affinity',
        'key_metric_badge': 'Petrichor #1',
        'thinking_level': 'high',
      });
      expect(m.modelUsed, 'gemini-4-neon');
      expect(m.thinkingLevel, 'high');
      expect(m.modelBadgeLabel, 'gemini-4-neon · thinking:high');
    });
  });

  group('Mobile-first <600dp viewport ergonomics', () {
    testWidgets('DataVizQuestionField enforces >=48dp touch targets at 375x812',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(375, 812);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final TextEditingController ctrl = TextEditingController();
      final FocusNode focus = FocusNode();
      addTearDown(ctrl.dispose);
      addTearDown(focus.dispose);

      await tester.pumpWidget(
        MaterialApp(
          theme: BgTheme.light(),
          home: Scaffold(
            body: Padding(
              padding: const EdgeInsets.all(16),
              child: Column(
                children: <Widget>[
                  DataVizQuestionField(
                    controller: ctrl,
                    focusNode: focus,
                    onSubmit: (_) {},
                    onMicPressed: () {},
                    isDictating: false,
                    isBusy: false,
                  ),
                  DataVizSuggestionChips(
                    suggestions: const <String>[
                      'Compare decades vs pressure',
                      'Top rain artists',
                    ],
                    onTap: (_) {},
                    enabled: true,
                  ),
                ],
              ),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      final Finder micBtn = find.widgetWithIcon(IconButton, Icons.mic_none);
      final Finder askBtn = find.widgetWithIcon(IconButton, Icons.arrow_forward);
      expect(tester.getSize(micBtn).height, greaterThanOrEqualTo(48));
      expect(tester.getSize(micBtn).width, greaterThanOrEqualTo(48));
      expect(tester.getSize(askBtn).height, greaterThanOrEqualTo(48));
      expect(tester.getSize(askBtn).width, greaterThanOrEqualTo(48));
    });

    testWidgets('DataVizScreen renders cleanly at narrow 360x800 mobile viewport without overflow',
        (WidgetTester tester) async {
      tester.view.physicalSize = const Size(360, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final DataVizConversation conv = DataVizConversation(
        transport: (
          String q, {
          required DataVizQnaPhaseSink onPhase,
          String? conversationId,
        }) async {
          onPhase(DataVizQnaPhase.drawing);
          return DataVizQnAResponseModel.fromJson(<String, dynamic>{
            'answer_text': 'Petrichor leads.',
            'spoken_summary': 'Petrichor.',
            'highlight_section': 'weather_affinity',
            'key_metric_badge': 'Petrichor #1',
            'model_used': 'gemini-4-neon',
            'thinking_level': 'medium',
          });
        },
      );
      addTearDown(conv.dispose);

      await tester.pumpWidget(
        ProviderScope(
          child: MaterialApp(
            theme: BgTheme.light(),
            home: DataVizScreen(conversation: conv),
          ),
        ),
      );
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      expect(tester.takeException(), isNull);
    });
  });
}
