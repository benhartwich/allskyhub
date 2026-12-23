import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/api/night_archive.dart';
import 'package:allskyhub_app/screens/night_archive_screen.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

import 'gallery_test.dart' show nightJson;
import 'hub_client_test.dart' show cameraJson;

Map<String, dynamic> night(
  String id, {
  double? clear,
  int meteors = 0,
  double moon = 0,
  double? sqm,
  int frames = 0,
  bool favorite = false,
  String note = '',
  String? shower,
  int aurora = 0,
}) => {
  'night_id': id,
  'clear_hours': clear,
  'estimated': false,
  'best_sqm': sqm,
  'darkest': (sqm ?? 0) > 21,
  'meteors': meteors,
  'shower': shower,
  'aurora': aurora,
  'storms': 0,
  'moon': moon,
  'favorite': favorite,
  'note': note,
  'keogram': false,
  'frames': frames,
  'first': null,
  'last': null,
  'products': 0,
  'events': 0,
  'sky': 0,
};

class FakeArchiveHub {
  List<Map<String, dynamic>>? nights = [
    night(
      '20261214',
      clear: 9.5,
      meteors: 39,
      moon: .29,
      sqm: 21.2,
      shower: 'Geminiden',
      frames: 2,
    ),
    night('20261124', clear: 8, meteors: 4, moon: 1),
    night('20261110', clear: 0),
    night('20250315', clear: 3),
  ];
  bool mayStar = true;
  String? refuse;
  final sent = <(String, Object?)>[];

  HubClient get client => HubClient(
    baseUrl: 'https://hub.example',
    token: 'tok',
    httpClient: MockClient((request) async {
      http.Response json(Object body, [int status = 200]) => http.Response(
        jsonEncode(body),
        status,
        headers: {'content-type': 'application/json; charset=utf-8'},
      );
      final path = request.url.path;
      if (path.endsWith('/archive')) {
        final found = nights;
        return found == null
            ? json({'detail': 'Not Found'}, 404)
            : json({'nights': found, 'may_star': mayStar});
      }
      if (request.method == 'PUT') {
        sent.add((path.split('/nights/').last, jsonDecode(request.body)));
        return refuse == null
            ? http.Response('', 204)
            : json({'detail': refuse!}, 409);
      }
      if (path.endsWith('/nights')) return json([nightJson]);
      if (path.endsWith('/frames')) return json(<Object>[]);
      return http.Response('', 404);
    }),
  );
}

Future<void> pump(WidgetTester tester, FakeArchiveHub hub) async {
  tester.view.physicalSize = const Size(420, 1600);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(
    MaterialApp(
      home: NightArchiveScreen(
        client: hub.client,
        camera: Camera.fromJson(cameraJson),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

void main() {
  test('filters and sorting as on the web', () {
    final all = [
      for (final n in FakeArchiveHub().nights!) ArchiveNight.fromJson(n),
    ];
    List<String> ids(Set<NightFilter> f, [NightSort s = NightSort.newest]) => [
      for (final n in searchNights(all, f, s)) n.id,
    ];
    expect(ids({}).first, '20261214');
    expect(ids({NightFilter.clear, NightFilter.noMoon}), [
      '20261214',
      '20250315',
    ]);
    expect(ids({NightFilter.meteors}), ['20261214']);
    expect(ids({NightFilter.clear}, NightSort.clearest), [
      '20261214',
      '20261124',
      '20250315',
    ]);
    expect([for (final n in all) n.level], [3, 3, 0, 2]);
  });

  testWidgets('calendar, filters and years', (tester) async {
    await pump(tester, FakeArchiveHub());
    expect(find.text('3 von 3 Nächten'), findsOneWidget);
    expect(
      find.text(
        '9,5 Std. klar · 39 Meteore · Geminiden · 21,2 mag · Mond 29 %',
      ),
      findsOneWidget,
    );
    await tester.tap(find.byKey(const ValueKey('filter-clear')));
    await tester.tap(find.byKey(const ValueKey('filter-noMoon')));
    await tester.pumpAndSettle();
    expect(find.text('1 von 3 Nächten'), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('filter-aurora')));
    await tester.pumpAndSettle();
    expect(find.textContaining('Keine Nacht passt'), findsOneWidget);
    await tester.tap(find.byKey(const Key('archive-year')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('2025').last);
    await tester.pumpAndSettle();
    expect(find.text('0 von 1 Nächten'), findsOneWidget);
  });

  testWidgets('a tap in the calendar opens the night', (tester) async {
    await pump(tester, FakeArchiveHub());
    final box = tester.getRect(find.byKey(const Key('archive-calendar')));
    final cell = (box.width - 30) / 31;
    Offset day(int month, int d) =>
        box.topLeft + Offset(30 + (d - .5) * cell, (month - .5) * 16);
    await tester.tapAt(day(6, 1)); // nothing there
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('night-note')), findsNothing);
    await tester.tapAt(day(11, 24));
    await tester.pumpAndSettle();
    expect(find.text('Di 24.11. → Mi 25.11.'), findsOneWidget);
    expect(find.textContaining('sind abgelaufen'), findsOneWidget);
  });

  testWidgets('a star, and one the hub refuses', (tester) async {
    final hub = FakeArchiveHub();
    await pump(tester, hub);
    final star = find.byKey(const ValueKey('star-20261214'));
    await tester.tap(star);
    await tester.pumpAndSettle();
    expect(hub.sent.single.$1, '20261214/favorite');
    expect(hub.sent.single.$2, {'on': true});
    expect(tester.widget<IconButton>(star).isSelected, true);
    hub.refuse = 'Mehr als 50 Favoriten pro Kamera gehen nicht.';
    final other = find.byKey(const ValueKey('star-20261124'));
    await tester.tap(other);
    await tester.pumpAndSettle();
    expect(find.text(hub.refuse!), findsOneWidget);
    expect(tester.widget<IconButton>(other).isSelected, false);
  });

  testWidgets('a note on the night, seen in the list too', (tester) async {
    final hub = FakeArchiveHub();
    await pump(tester, hub);
    await tester.tap(find.text('Mo 14.12. → Di 15.12.'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('night-note')));
    await tester.pumpAndSettle();
    await tester.enterText(find.byKey(const Key('note-field')), ' Schön! ');
    await tester.tap(find.text('Speichern'));
    await tester.pumpAndSettle();
    expect(hub.sent.single.$1, '20261214/note');
    expect(hub.sent.single.$2, {'text': 'Schön!'});
    expect(find.byKey(const Key('night-note-text')), findsOneWidget);
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Schön!'), findsOneWidget);
  });

  testWidgets('who only looks sees stars but sets none', (tester) async {
    final hub = FakeArchiveHub()..mayStar = false;
    hub.nights![0]['favorite'] = true;
    await pump(tester, hub);
    final star = find.byKey(const ValueKey('star-20261214'));
    expect(tester.widget<IconButton>(star).onPressed, isNull);
    expect(find.byKey(const ValueKey('star-20261124')), findsNothing);
  });

  testWidgets('an older hub shows the list as before', (tester) async {
    await pump(tester, FakeArchiveHub()..nights = null);
    expect(find.text('Di 06.10. → Mi 07.10.'), findsOneWidget);
    expect(find.textContaining('2 Bilder'), findsOneWidget);
  });
}
