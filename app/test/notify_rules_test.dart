import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/api/notify_rules.dart';
import 'package:allskyhub_app/screens/notify_rules_screen.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

/// Rules as the hub keeps them (api/app_rules.py), Orion over a camera called Garten.
class FakeRulesHub {
  final rules = <Map<String, dynamic>>[];
  final calls = <(String, String, Object?)>[];
  int cameras = 1;
  String? problem;
  String? refuse;

  static http.Response _json(Object body, [int status = 200]) => http.Response(
    jsonEncode(body),
    status,
    headers: {'content-type': 'application/json; charset=utf-8'},
  );

  Map<String, dynamic> _kept(Map<String, dynamic> body, String id) => {
    ...body,
    'id': id,
    'enabled': true,
    'sentence': 'Satz zu ${body['name']}',
    'problem': null,
  };

  HubClient get client => HubClient(
    baseUrl: 'https://hub.example',
    token: 'tok',
    httpClient: MockClient((request) async {
      final path = request.url.path.replaceFirst('/api/v1/account/rules', '');
      final body = request.body.isEmpty ? null : jsonDecode(request.body);
      calls.add((request.method, path, body));
      if (path == '/preview') {
        return _json({
          'sentence': 'Sag mir abends Bescheid.',
          'nights': [
            for (var i = 0; i < 30; i++)
              {'day': '$i.12.', 'state': i < 4 ? 'fits' : 'cloudy'},
          ],
        });
      }
      switch ((request.method, path)) {
        case ('GET', ''):
          return _json({
            'rules': rules,
            'cameras': [
              for (var i = 0; i < cameras; i++)
                {'id': 'cam$i', 'name': i == 0 ? 'Garten' : 'Dach'},
            ],
            'objects': [
              {'key': 'jupiter', 'label': 'Jupiter'},
              {'key': 'M42', 'label': 'M42 Orionnebel'},
            ],
            'presets': [
              {
                'name': 'Ein Objekt steht gut',
                'spec': {
                  'when': 'evening',
                  'clear': true,
                  'hours': 2,
                  'no_moon': true,
                  'object': 'M42',
                  'altitude': 30,
                  'sqm': null,
                },
              },
              {
                'name': 'Es klart auf',
                'spec': {'when': 'now', 'clear': true},
              },
            ],
            'max_rules': 10,
            'push_available': true,
            'mail_available': true,
          });
        case ('POST', ''):
          if (refuse != null) return _json({'detail': refuse}, 400);
          final rule = _kept(body as Map<String, dynamic>, 'r${rules.length}');
          rules.add(rule);
          return _json(rule, 201);
        case ('DELETE', _):
          rules.clear();
          return http.Response('', 204);
        case ('POST', '/r0/test'):
          return _json({...rules.first, 'problem': problem});
        case ('PUT', '/r0/enabled'):
          rules.first['enabled'] =
              (body as Map<String, dynamic>)['enabled'] as bool;
          return _json(rules.first);
        case ('PUT', '/r0'):
          rules[0] = _kept(body as Map<String, dynamic>, 'r0');
          return _json(rules.first);
      }
      return _json({'detail': 'Not Found'}, 404);
    }),
  );
}

Future<void> pump(WidgetTester tester, FakeRulesHub hub) async {
  tester.view.physicalSize = const Size(420, 2600);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(
    MaterialApp(home: NotifyRulesScreen(client: hub.client)),
  );
  await tester.pumpAndSettle();
}

Map<String, dynamic> body(FakeRulesHub hub, String method, String path) =>
    hub.calls.lastWhere((c) => c.$1 == method && c.$2 == path).$3!
        as Map<String, dynamic>;

void main() {
  test('a tapped message of a rule leads to its camera', () {
    expect(cameraOfRule({'kind': 'rule', 'camera': 'abc123'}), 'abc123');
    expect(cameraOfRule({'kind': 'rule', 'camera': '../x'}), isNull);
    expect(cameraOfRule({'kind': 'rule'}), isNull);
    expect(cameraOfRule({'kind': 'aurora', 'camera': 'abc123'}), isNull);
  });

  testWidgets('a new rule from the first preset, changed and saved', (
    tester,
  ) async {
    final hub = FakeRulesHub();
    await pump(tester, hub);
    await tester.tap(find.byKey(const Key('rule-add')));
    await tester.pumpAndSettle();
    expect(find.text('Sag mir abends Bescheid.'), findsOneWidget);
    expect(find.text('4 der letzten 30 Nächte'), findsOneWidget);
    expect(find.text('mindestens 2 Std. am Stück'), findsOneWidget);
    expect(find.byKey(const Key('rule-dark')), findsNothing);
    expect(find.byKey(const Key('rule-camera')), findsNothing); // only one

    await tester.enterText(find.byKey(const Key('rule-name')), 'Orion');
    await tester.tap(find.byKey(const Key('rule-now')));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(find.byKey(const Key('rule-hours')), findsNothing);
    await tester.tap(find.byKey(const Key('rule-dark')));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(find.text('dunkler als 21,0 mag'), findsOneWidget);
    await tester.tap(find.byKey(const Key('rule-push')));
    await tester.tap(find.byKey(const Key('rule-mail')));
    await tester.pump();
    await tester.tap(find.byKey(const Key('rule-save')));
    await tester.pumpAndSettle();

    final sent = body(hub, 'POST', '');
    expect(sent['name'], 'Orion');
    expect(sent['camera'], 'cam0');
    expect(sent['by_push'], false);
    expect(sent['by_mail'], true);
    expect(sent['spec'], {
      'when': 'now',
      'clear': true,
      'hours': 2,
      'no_moon': true,
      'object': 'M42',
      'altitude': 30,
      'sqm': 21,
    });
    expect(find.text('Satz zu Orion'), findsOneWidget); // back in the list
  });

  testWidgets('without a condition nothing can be saved', (tester) async {
    final hub = FakeRulesHub();
    await pump(tester, hub);
    await tester.tap(find.byKey(const Key('rule-add')));
    await tester.pumpAndSettle();
    for (final key in ['rule-clear', 'rule-moon', 'rule-object']) {
      await tester.tap(find.byKey(Key(key)));
      await tester.pumpAndSettle(const Duration(milliseconds: 500));
    }
    expect(find.text('Wähle mindestens eine Bedingung.'), findsOneWidget);
    final save = tester.widget<FilledButton>(
      find.byKey(const Key('rule-save')),
    );
    expect(save.onPressed, isNull);
    // The object is remembered while its condition is off.
    await tester.tap(find.byKey(const Key('rule-object')));
    await tester.pumpAndSettle(const Duration(milliseconds: 500));
    expect(find.text('M42 Orionnebel'), findsOneWidget);
  });

  testWidgets('the hub\'s refusal is shown and the form stays', (tester) async {
    final hub = FakeRulesHub()..refuse = 'Gib der Regel einen Namen.';
    await pump(tester, hub);
    await tester.tap(find.byKey(const Key('rule-add')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('rule-push')));
    await tester.pump();
    await tester.tap(find.byKey(const Key('rule-save')));
    await tester.pumpAndSettle();
    expect(find.text('Gib der Regel einen Namen.'), findsOneWidget);
    expect(find.byKey(const Key('rule-save')), findsOneWidget);
  });

  testWidgets('switch, change, test and delete a kept rule', (tester) async {
    final hub = FakeRulesHub()
      ..cameras = 2
      ..problem = 'Der Server antwortet nicht rechtzeitig.';
    hub.rules.add({
      'id': 'r0',
      'name': 'Klar',
      'camera': 'cam1',
      'enabled': true,
      'spec': {'when': 'evening', 'clear': true, 'hours': 3},
      'sentence': 'Drei Stunden klar.',
      'by_push': false,
      'by_mail': true,
      'webhook': 'https://ntfy.example/x',
      'webhook_format': 'json',
      'problem': null,
    });
    await pump(tester, hub);
    expect(find.text('Dach\nDrei Stunden klar.'), findsOneWidget);
    await tester.tap(find.byType(Switch));
    await tester.pumpAndSettle();
    expect(body(hub, 'PUT', '/r0/enabled'), {'enabled': false});

    await tester.tap(find.text('Klar'));
    await tester.pumpAndSettle();
    expect(find.text('https://ntfy.example/x'), findsOneWidget);
    await tester.tap(find.byKey(const Key('rule-test')));
    await tester.pumpAndSettle();
    expect(
      find.text('Der Server antwortet nicht rechtzeitig.'),
      findsOneWidget,
    );
    await tester.tap(find.byKey(const Key('rule-save')));
    await tester.pumpAndSettle();
    final sent = body(hub, 'PUT', '/r0');
    expect(sent['camera'], 'cam1');
    expect(sent['webhook'], 'https://ntfy.example/x');
    expect(sent['webhook_format'], 'json');

    await tester.tap(find.text('Klar'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('rule-delete')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Löschen'));
    await tester.pumpAndSettle();
    expect(find.text('Klar'), findsNothing);
  });

  testWidgets('a rule whose camera is gone can still be deleted', (
    tester,
  ) async {
    final hub = FakeRulesHub()..cameras = 0;
    hub.rules.add({
      'id': 'r0',
      'name': 'Klar',
      'camera': 'gone',
      'enabled': true,
      'spec': {'when': 'evening', 'clear': true},
      'sentence': 'Zwei Stunden klar.',
      'by_push': true,
      'by_mail': false,
      'webhook': 'https://ntfy.example/x',
      'webhook_format': 'text',
      'problem': null,
    });
    await pump(tester, hub);
    expect(find.textContaining('Kamera nicht mehr geteilt'), findsOneWidget);
    expect(find.byType(Switch), findsNothing);
    await tester.tap(find.text('Klar')); // no form without a camera
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('rule-save')), findsNothing);
    await tester.tap(find.byKey(const ValueKey('rule-delete-r0')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Löschen'));
    await tester.pumpAndSettle();
    expect(hub.rules, isEmpty);
    expect(
      find.textContaining('Regeln gehören zu einer Kamera'),
      findsOneWidget,
    );
  });

  testWidgets('no camera, and a hub that does not know rules yet', (
    tester,
  ) async {
    await pump(tester, FakeRulesHub()..cameras = 0);
    expect(
      find.textContaining('Regeln gehören zu einer Kamera'),
      findsOneWidget,
    );
    expect(find.byKey(const Key('rule-add')), findsNothing);
    final old = HubClient(
      baseUrl: 'https://hub.example',
      token: 'tok',
      httpClient: MockClient((_) async => http.Response('{"detail":"x"}', 404)),
    );
    await tester.pumpWidget(
      MaterialApp(
        key: UniqueKey(),
        home: NotifyRulesScreen(client: old),
      ),
    );
    await tester.pumpAndSettle();
    expect(
      find.textContaining('kennt eigene Regeln noch nicht'),
      findsOneWidget,
    );
  });
}
