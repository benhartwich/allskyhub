import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/screens/home_assistant_screen.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

void main() {
  testWidgets('creates a Home Assistant key and shows it with the hub', (
    tester,
  ) async {
    final asked = <Uri>[];
    final client = HubClient(
      baseUrl: 'https://hub.example',
      token: 'tok',
      httpClient: MockClient((request) async {
        asked.add(request.url);
        if (request.method == 'DELETE') return http.Response('', 204);
        return http.Response(jsonEncode({'token': 'ha-key-1'}), 200);
      }),
    );
    final camera = Camera.fromJson({
      'id': 'cam1',
      'name': 'Garten',
      'profile': 'zwo',
      'online': true,
    });
    await tester.pumpWidget(
      MaterialApp(
        home: HomeAssistantScreen(client: client, camera: camera),
      ),
    );
    expect(find.text('Für Home Assistant verwenden'), findsOneWidget);
    await tester.tap(find.byKey(const Key('ha-create')));
    await tester.pumpAndSettle();
    expect(asked.single.path, '/api/v1/cameras/cam1/widget');
    expect(asked.single.queryParameters, {'purpose': 'home_assistant'});
    expect(find.text('ha-key-1'), findsOneWidget);
    expect(find.text('https://hub.example'), findsOneWidget);

    final remove = find.byKey(const Key('ha-remove'));
    await tester.ensureVisible(remove);
    await tester.tap(remove);
    await tester.pumpAndSettle();
    expect(asked.last.path, '/api/v1/cameras/cam1/widget');
    expect(asked.last.queryParameters, {'purpose': 'home_assistant'});
    expect(find.text('ha-key-1'), findsNothing);
    expect(find.byKey(const Key('ha-create')), findsOneWidget);
  });
}
