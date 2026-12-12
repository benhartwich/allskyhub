import 'package:allskyhub_app/screens/timelapse_player.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:video_player/video_player.dart';

void main() {
  test('frames step one at a time in both directions', () {
    const fps = 25.0;
    var t = Duration.zero;
    final seen = <int>[frameAt(t, fps)];
    for (final step in [1, 1, 1, 1, -1, -1, -1, -1, -1]) {
      t = frameTime(frameAt(t, fps) + step, fps);
      seen.add(frameAt(t, fps));
    }
    expect(seen, [0, 1, 2, 3, 4, 3, 2, 1, 0, 0]);
  });

  test('frame k covers [k/fps, (k+1)/fps)', () {
    expect(frameAt(const Duration(milliseconds: 39), 25), 0);
    expect(frameAt(const Duration(milliseconds: 40), 25), 1);
    expect(frameTime(2, 25), const Duration(milliseconds: 100));
  });

  test('clock and speed labels', () {
    expect(
      clockMs(const Duration(minutes: 1, milliseconds: 5250)),
      '01:05.250',
    );
    expect(clockMs(Duration.zero), '00:00.000');
    expect(timelapseSpeeds.map(speedLabel), [
      '0,1×',
      '0,25×',
      '0,5×',
      '1×',
      '2×',
    ]);
  });

  testWidgets('the magnifier follows the finger when switched on', (
    tester,
  ) async {
    final video = VideoPlayerController.networkUrl(
      Uri.parse('https://example.org/t.mp4'),
    );
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(body: TimelapsePlayer(video: video)),
      ),
    );
    expect(find.byKey(const ValueKey('timelapse-lens')), findsNothing);

    await tester.tap(find.byKey(const ValueKey('lens-toggle')));
    await tester.pump();
    expect(find.text('Vergrößerung 2,5×'), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('timelapse-stage')));
    await tester.pump();
    expect(find.byKey(const ValueKey('timelapse-lens')), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('lens-toggle')));
    await tester.pump();
    expect(find.byKey(const ValueKey('timelapse-lens')), findsNothing);
  });
}
