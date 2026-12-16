import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/api/place_store.dart';
import 'package:allskyhub_app/api/session_store.dart';
import 'package:allskyhub_app/main.dart';
import 'package:allskyhub_app/platform/location.dart';
import 'package:allskyhub_app/platform/push.dart';
import 'package:allskyhub_app/screens/camera_screen.dart';
import 'package:allskyhub_app/year_review.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

import 'hub_client_test.dart' show cameraJson;

final _id = cameraJson['id']! as String;

Map<String, dynamic> _period(String label, int nights) => {
  'label': label,
  'nights': nights,
  'clear_nights': 0,
  'clear_hours': 0.0,
  'best_sqm': null,
  'meteors': 0,
  'aurora': 0,
  'storms': 0,
};

/// A hub whose camera has a review of [reviewYear] (none: null); [asked] collects paths.
MockClient _hub({int? reviewYear, List<String>? asked}) =>
    MockClient((request) async {
      final path = request.url.path;
      asked?.add('${request.method} ${request.url.path}');
      http.Response json(Object body) => http.Response(
        jsonEncode(body),
        200,
        headers: {'content-type': 'application/json'},
      );
      if (path == '/api/v1/cameras/$_id/stats') {
        final year = int.parse(request.url.queryParameters['year'] ?? '0');
        return json({
          'year': year,
          'months': [for (var i = 1; i <= 12; i++) _period('M$i', 0)],
          'total': _period('$year', 4),
          'showers': <String, int>{},
          'years': [year],
          'review_year': year == reviewYear ? year : null,
        });
      }
      if (path.startsWith('/api/v1/cameras/$_id/year-review/') &&
          request.method == 'POST') {
        return json({'url': 'https://hub.example/app-link/abc'});
      }
      if (path == '/api/v1/cameras') return json([cameraJson]);
      if (path == '/api/v1/public/cameras') return json(<Object>[]);
      if (path == '/api/v1/public/feed') return json({'events': <Object>[]});
      return json(cameraJson);
    });

class _NoLocation implements LocationSource {
  @override
  Future<LocationResult> current() async =>
      const LocationResult.missing(LocationProblem.denied);

  @override
  Future<String?> timezone() async => null;
}

void main() {
  test('the review is pointed to from 15 December to the end of January', () {
    expect(reviewSeason(DateTime(2026, 12, 14)), isNull);
    expect(reviewSeason(DateTime(2026, 12, 15)), 2026);
    expect(reviewSeason(DateTime(2026, 12, 31)), 2026);
    expect(reviewSeason(DateTime(2027, 1, 31)), 2026);
    expect(reviewSeason(DateTime(2027, 2, 1)), isNull);
    expect(reviewSeason(DateTime(2026, 7, 1)), isNull);
  });

  test('only the review\'s push message names a review', () {
    expect(
      reviewOfPush({
        'kind': 'year_review',
        'path': '/cameras/abc123/jahr/2026',
      }),
      (cameraId: 'abc123', year: 2026),
    );
    expect(
      reviewOfPush({'kind': 'meteor', 'path': '/cameras/abc123/jahr/2026'}),
      isNull,
    );
    expect(
      reviewOfPush({'kind': 'year_review', 'path': '/cameras/abc123'}),
      isNull,
    );
    expect(
      reviewOfPush({
        'kind': 'year_review',
        'path': 'https://x.example/cameras/a/jahr/2026',
      }),
      isNull,
    );
    expect(reviewOfPush({'kind': 'year_review'}), isNull);
    expect(reviewOfPush({}), isNull);
  });

  Future<List<Uri>> camera(
    WidgetTester tester, {
    required DateTime day,
    int? reviewYear,
    List<String>? asked,
  }) async {
    tester.view.physicalSize = const Size(400, 1600);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    final opened = <Uri>[];
    await tester.pumpWidget(
      MaterialApp(
        home: CameraScreen(
          client: HubClient(
            baseUrl: 'https://hub.example',
            token: 'tok',
            httpClient: _hub(reviewYear: reviewYear, asked: asked),
          ),
          camera: Camera.fromJson({...cameraJson, 'latest_image_at': null}),
          today: () => day,
          openLink: (uri) async => opened.add(uri),
        ),
      ),
    );
    await tester.pump();
    await tester.pump();
    return opened;
  }

  testWidgets('the camera page points to the review in its season', (
    tester,
  ) async {
    final opened = await camera(
      tester,
      day: DateTime(2027, 1, 10),
      reviewYear: 2026,
    );
    expect(find.text('Mein Allsky-Jahr 2026'), findsOneWidget);
    await tester.tap(find.byKey(const Key('camera-year-review')));
    await tester.pump();
    await tester.pump();
    expect(opened, [Uri.parse('https://hub.example/app-link/abc')]);
    await tester.pumpWidget(const SizedBox()); // stops the screen's timer
  });

  testWidgets('no pointer without a review, and no question out of season', (
    tester,
  ) async {
    await camera(tester, day: DateTime(2026, 12, 20));
    expect(find.byKey(const Key('camera-year-review')), findsNothing);
    await tester.pumpWidget(const SizedBox());

    final asked = <String>[];
    await camera(
      tester,
      day: DateTime(2026, 7, 1),
      reviewYear: 2026,
      asked: asked,
    );
    expect(find.byKey(const Key('camera-year-review')), findsNothing);
    expect(asked.where((p) => p.endsWith('/stats')), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('tapping the review\'s notification opens the review', (
    tester,
  ) async {
    final push = NoPush();
    pushService = push;
    addTearDown(() => pushService = FirebasePush());
    final opened = <Uri>[];
    final asked = <String>[];
    final hub = _hub(reviewYear: 2026, asked: asked);
    final store = MemorySessionStore();
    await store.save(const StoredSession('https://hub.example', 'tok'));
    await tester.pumpWidget(
      AllskyApp(
        store: store,
        places: MemoryPlaceStore(),
        location: _NoLocation(),
        clientFor: (url, token) =>
            HubClient(baseUrl: url, token: token, httpClient: hub),
        openLink: (uri) async => opened.add(uri),
      ),
    );
    await tester.pumpAndSettle();
    expect(push.opened, isNotNull);

    push.opened!({'kind': 'meteor', 'path': '/cameras/$_id/events/x'});
    await tester.pumpAndSettle();
    expect(opened, isEmpty);

    push.opened!({'kind': 'year_review', 'path': '/cameras/$_id/jahr/2026'});
    await tester.pumpAndSettle();
    expect(asked, contains('POST /api/v1/cameras/$_id/year-review/2026/link'));
    expect(opened, [Uri.parse('https://hub.example/app-link/abc')]);
  });
}
