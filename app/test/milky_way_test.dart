import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/screens/milky_way.dart';
import 'package:allskyhub_app/screens/product_screens.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

Map<String, dynamic> _picture(
  String night, {
  int? frames,
  List<String> finds = const [],
  int more = 0,
}) => {
  'night_id': night,
  'frames': frames,
  'finds': finds,
  'more': more,
  'product': {
    'kind': 'deepstack',
    'name': 'deepstack.jpg',
    'content_type': 'image/jpeg',
    'size': 3,
    'duration_s': null,
    'has_full': true,
    'has_thumb': true,
    'pending': false,
  },
};

Future<void> _show(WidgetTester tester, http.Response pictures) async {
  final client = HubClient(
    baseUrl: 'https://hub.example',
    token: 'tok',
    httpClient: MockClient(
      (request) async => request.url.path.endsWith('/cameras/cam/milkyway')
          ? pictures
          : http.Response('{}', 404),
    ),
  );
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(
        body: ListView(
          children: [MilkyWayCard(client: client, cameraId: 'cam')],
        ),
      ),
    ),
  );
  await tester.pump();
  await tester.pump();
}

http.Response _json(Object body) => http.Response(
  jsonEncode(body),
  200,
  headers: {'content-type': 'application/json; charset=utf-8'},
);

void main() {
  testWidgets('the newest Milky Way picture is on the camera page', (
    tester,
  ) async {
    await _show(
      tester,
      _json([
        _picture(
          '20261010',
          frames: 58,
          finds: ['Andromedagalaxie', 'Plejaden'],
          more: 9,
        ),
        _picture('20261003'),
      ]),
    );
    expect(
      find.text('Nacht 10./11.10.2026 · aus 58 Aufnahmen'),
      findsOneWidget,
    );
    expect(
      find.text('Zu sehen: Andromedagalaxie, Plejaden und 9 weitere'),
      findsOneWidget,
    );
    await tester.ensureVisible(find.byKey(const Key('milky-way-all')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('milky-way-all')));
    await tester.pumpAndSettle();
    expect(find.text('Nacht 3./4.10.2026'), findsOneWidget);
    await tester.tap(find.text('Nacht 3./4.10.2026'));
    await tester.pumpAndSettle();
    expect(find.byType(ProductImageScreen), findsOneWidget);
  });

  testWidgets('one picture has no earlier nights', (tester) async {
    await _show(tester, _json([_picture('20261010', frames: 58)]));
    expect(find.byKey(const Key('milky-way')), findsOneWidget);
    expect(find.byKey(const Key('milky-way-all')), findsNothing);
    expect(find.textContaining('Zu sehen'), findsNothing);
    await tester.ensureVisible(find.byKey(const Key('milky-way-open')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('milky-way-open')));
    await tester.pumpAndSettle();
    expect(find.byType(ProductImageScreen), findsOneWidget);
  });

  testWidgets('without pictures, or on an older hub, there is no card', (
    tester,
  ) async {
    await _show(tester, _json(<Object>[]));
    expect(find.byKey(const Key('milky-way')), findsNothing);
    await _show(tester, http.Response('{}', 404));
    expect(find.byKey(const Key('milky-way')), findsNothing);
  });
}
