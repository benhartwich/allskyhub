import 'dart:convert';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/design.dart';
import 'package:allskyhub_app/screens/camera_sky.dart';
import 'package:allskyhub_app/screens/globe.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

Widget _host(Widget child) => MaterialApp(
  home: Scaffold(body: SingleChildScrollView(child: child)),
);

const _overlayJson = {
  'width': 1200,
  'height': 1200,
  'font': 17.1,
  'lines': 'M100.0 100.0L200.0 200.0L300.0 150.0 M500 500L520 540',
  'names': [
    {'x': 150, 'y': 150, 'text': 'Pegasus'},
  ],
  'cardinals': [
    {'x': 600, 'y': 20, 'text': 'N'},
  ],
  'stars': [
    {'x': 892.0, 'y': 520.0, 'text': 'Vega', 'trail': ''},
  ],
  'grid': ['M0 0L10 10'],
  'grid_labels': [
    {'x': 600.0, 'y': 300.0, 'text': '30°', 'trail': ''},
  ],
  'grid_cardinals': [
    {'x': 600.0, 'y': 40.0, 'text': 'N', 'trail': ''},
  ],
  'planets': [
    {'x': 456.0, 'y': 880.0, 'text': 'Saturn', 'trail': ''},
  ],
  'satellites': [
    {
      'x': 522.0,
      'y': 775.0,
      'text': 'Raumstation ISS',
      'trail': 'M782.8 854.5L749.3 848.4',
    },
  ],
  'tracks': <Object>[],
  'at': '2026-10-19T04:33:08+00:00',
  'aircraft': <Object>[],
  'aircraft_credit': 'Aircraft data: adsb.lol (ODbL)',
};

void main() {
  test('SVG paths of M and L become polylines', () {
    expect(parseSvgPath('M1 2L3 4L5.5 -6 M7,8L9 10'), [
      [(1.0, 2.0), (3.0, 4.0), (5.5, -6.0)],
      [(7.0, 8.0), (9.0, 10.0)],
    ]);
    expect(parseSvgPath(''), isEmpty);
  });

  test('the overlay from the hub', () {
    final o = SkyOverlay.fromJson(
      jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
    );
    expect((o.width, o.height), (1200.0, 1200.0));
    expect(o.lines, hasLength(2));
    expect(o.stars.single.text, 'Vega');
    expect(o.satellites.single.trail, [(782.8, 854.5), (749.3, 848.4)]);
    expect(o.gridLabels.map((m) => m.text), ['30°', 'N']);
  });

  testWidgets('the telescope cross (roadmap R5)', (tester) async {
    final o = SkyOverlay.fromJson(
      jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
    );
    expect(o.telescope, isNull); // older hubs send none
    final scoped = SkyOverlay.fromJson({
      ...jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
      'telescope': {'x': 600, 'y': 600, 'target': null},
    });
    expect((scoped.telescope!.x, scoped.telescope!.y), (600.0, 600.0));
    expect(scoped.telescope!.target, isNull);
    await tester.pumpWidget(
      _host(
        SizedBox(
          width: 300,
          height: 300,
          child: CustomPaint(painter: SkyOverlayPainter(scoped, const {})),
        ),
      ),
    );
    expect(tester.takeException(), isNull);
  });

  testWidgets('the layers paint and switch', (tester) async {
    final overlay = SkyOverlay.fromJson(
      jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
    );
    shownLayers.value = {};
    await tester.pumpWidget(
      _host(
        Column(
          children: [
            const LayerChips(),
            SizedBox(
              width: 300,
              height: 300,
              child: ValueListenableBuilder<Set<SkyLayer>>(
                valueListenable: shownLayers,
                builder: (_, shown, _) =>
                    CustomPaint(painter: SkyOverlayPainter(overlay, shown)),
              ),
            ),
          ],
        ),
      ),
    );
    await tester.tap(find.byKey(const Key('layer-satellites')));
    await tester.tap(find.byKey(const Key('layer-stars')));
    await tester.pump();
    expect(shownLayers.value, {SkyLayer.satellites, SkyLayer.stars});
    for (final l in SkyLayer.values) {
      shownLayers.value = {l};
      await tester.pump();
    }
    expect(tester.takeException(), isNull);
    shownLayers.value = {};
  });

  testWidgets('orientation line and the sky tiles from the status', (
    tester,
  ) async {
    final status = {
      'orientation': {
        'north_deg': 78.4,
        'mirrored': true,
        'stars': 412,
        'rms_deg': 0.08,
        'solved_at': DateTime.now()
            .subtract(const Duration(hours: 3))
            .toUtc()
            .toIso8601String(),
      },
      'sky': {
        'at': DateTime.now().toUtc().toIso8601String(),
        'stars': 412,
        'cloud_cover': 0.083,
        'sqm_mag': 20.63,
        'transparency': 0.12,
        'cloud_map': [
          0.9,
          0.8,
          0.2,
          0,
          0,
          null,
          0.1,
          0.6,
          ...List.filled(16, 0),
        ],
      },
    };
    await tester.pumpWidget(
      _host(
        Column(
          children: [
            OrientationLine(status: status),
            SkyNowCard(status: status),
          ],
        ),
      ),
    );
    expect(find.text('gut eingemessen'), findsOneWidget);
    expect(find.text('Abweichung 0,08°'), findsOneWidget);
    expect(find.text('Norden bei 78°'), findsOneWidget);
    expect(find.text('412'), findsOneWidget);
    expect(find.text('8 %'), findsOneWidget);
    expect(find.text('20,6'), findsOneWidget);
    expect(find.byKey(const Key('cloud-map')), findsOneWidget);

    await tester.pumpWidget(
      _host(
        const Column(
          children: [
            OrientationLine(status: {}),
            SkyNowCard(status: {}),
          ],
        ),
      ),
    );
    expect(find.byKey(const Key('orientation-line')), findsNothing);
    expect(find.byKey(const Key('sky-now')), findsNothing);
  });

  test('image angle of an azimuth, mirrored or not (SPEC §6.3)', () {
    expect(imageAngle(90, 0, true), -90); // east left
    expect(imageAngle(90, 0, false), 90); // east right
    expect(imageAngle(0, 78, true), 78);
  });

  testWidgets('satellites now and tonight', (tester) async {
    final asked = <String>[];
    final hub = MockClient((request) async {
      asked.add(request.url.queryParameters['f'] ?? '');
      final f = request.url.queryParameters['f'];
      return http.Response(
        jsonEncode({
          'located': true,
          'loaded': true,
          'now': f == 'nacht'
              ? []
              : [
                  {
                    'norad': 25544,
                    'name': 'Raumstation ISS',
                    'altitude': 59.1,
                    'azimuth': 160.0,
                    'height_km': 420,
                    'sunlit': true,
                    'naked_eye': true,
                    'in_picture': true,
                  },
                ],
          'passes': f == 'nacht'
              ? [
                  {
                    'norad': 25544,
                    'name': 'Raumstation ISS',
                    'start': '2026-11-14T04:30:00+00:00',
                    'end': '2026-11-14T04:36:00+00:00',
                    'top_altitude': 59.0,
                    'top_azimuth': 160.0,
                    'start_azimuth': 240.0,
                    'end_azimuth': 90.0,
                  },
                ]
              : [],
        }),
        200,
      );
    });
    final client = HubClient(
      baseUrl: 'https://hub.example',
      token: 't',
      httpClient: hub,
    );
    await tester.pumpWidget(
      _host(SatellitesCard(client: client, cameraId: 'cam1')),
    );
    await tester.pumpAndSettle();
    expect(find.text('Raumstation ISS'), findsOneWidget);
    expect(find.text('mit bloßem Auge'), findsOneWidget);
    expect(find.text('im Bild'), findsOneWidget);
    await tester.tap(find.text('Diese Nacht'));
    await tester.pumpAndSettle();
    expect(asked, ['jetzt', 'nacht']);
    expect(find.textContaining('bis 59° S'), findsOneWidget);
  });

  testWidgets('weather balloons: a chip only when some are near (app 1.5.0)', (
    tester,
  ) async {
    final without = SkyOverlay.fromJson(
      jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
    );
    expect(without.balloons, isEmpty);
    final withBalloon = SkyOverlay.fromJson(
      jsonDecode(
            jsonEncode({
              ..._overlayJson,
              'balloons': [
                {
                  'x': 600.0,
                  'y': 300.0,
                  'text': 'Wetterballon · 30,1 km ↑ · 100 km entfernt',
                  'trail': 'M600 400L600 300',
                },
              ],
              'balloons_credit': 'Wetterballons: SondeHub (CC BY-SA 2.0)',
            }),
          )
          as Map<String, dynamic>,
    );
    shownLayers.value = {};
    await tester.pumpWidget(_host(LayerChips(overlay: without)));
    expect(find.byKey(const Key('layer-balloons')), findsNothing);
    await tester.pumpWidget(
      _host(
        Column(
          children: [
            LayerChips(overlay: withBalloon),
            SizedBox(
              width: 300,
              height: 300,
              child: ValueListenableBuilder<Set<SkyLayer>>(
                valueListenable: shownLayers,
                builder: (_, shown, _) =>
                    CustomPaint(painter: SkyOverlayPainter(withBalloon, shown)),
              ),
            ),
          ],
        ),
      ),
    );
    expect(find.byKey(const Key('balloons-credit')), findsNothing);
    await tester.tap(find.byKey(const Key('layer-balloons')));
    await tester.pump();
    expect(find.text('Wetterballons: SondeHub (CC BY-SA 2.0)'), findsOneWidget);
    expect(tester.takeException(), isNull);
    shownLayers.value = {};
  });

  testWidgets(
    'sky brightness: a chip and a legend only with a night map (L37)',
    (tester) async {
      final without = SkyOverlay.fromJson(
        jsonDecode(jsonEncode(_overlayJson)) as Map<String, dynamic>,
      );
      expect(without.brightness, isEmpty);
      final mapped = SkyOverlay.fromJson(
        jsonDecode(
              jsonEncode({
                ..._overlayJson,
                'brightness': {
                  'night_id': '20261108',
                  'flat': 'twilight',
                  'scale': [17.0, 22.0],
                  'cells': [
                    {
                      'path': 'M600 100L700 120L680 200L600 190Z',
                      'value': 21.5,
                      'color': '#104281',
                      'label': 'N · 65–90°: 21,50',
                    },
                    {
                      'path': 'M100 600L200 620L180 700L100 690Z',
                      'value': 19.0,
                      'color': '#6da7ec',
                      'label': 'SSW · 15–40°: 19,00',
                    },
                  ],
                },
              }),
            )
            as Map<String, dynamic>,
      );
      expect(mapped.brightness, hasLength(2));
      expect(mapped.brightness.first.outline, hasLength(4));
      expect(mapped.brightness.first.argb, 0xFF104281);
      shownLayers.value = {};
      await tester.pumpWidget(_host(LayerChips(overlay: without)));
      expect(find.byKey(const Key('layer-brightness')), findsNothing);
      await tester.pumpWidget(
        _host(
          Column(
            children: [
              LayerChips(overlay: mapped),
              SizedBox(
                width: 300,
                height: 300,
                child: ValueListenableBuilder<Set<SkyLayer>>(
                  valueListenable: shownLayers,
                  builder: (_, shown, _) =>
                      CustomPaint(painter: SkyOverlayPainter(mapped, shown)),
                ),
              ),
            ],
          ),
        ),
      );
      expect(find.byKey(const Key('brightness-legend')), findsNothing);
      await tester.tap(find.byKey(const Key('layer-brightness')));
      await tester.pump();
      expect(
        find.textContaining('Hellste Richtung SSW · 15–40°: 19,00'),
        findsOneWidget,
      );
      expect(find.textContaining('Nacht 08.11.'), findsOneWidget);
      expect(tester.takeException(), isNull);
      shownLayers.value = {};
    },
  );

  testWidgets('flat line and star size tile (app 1.5.0)', (tester) async {
    final at = DateTime.now()
        .subtract(const Duration(hours: 3))
        .toUtc()
        .toIso8601String();
    Future<void> show(Map<String, dynamic> status, {double? usual}) =>
        tester.pumpWidget(
          _host(
            Column(
              children: [
                FlatLine(status: status),
                SkyNowCard(status: status, hfrUsual: usual),
              ],
            ),
          ),
        );
    await show({
      'flat': {'source': 'twilight', 'at': at, 'max_gain': 1.42},
      'sky': {'stars': 212, 'hfr': 1.84},
    }, usual: 1.8);
    expect(find.text('Flat gemessen'), findsOneWidget);
    expect(find.text('Dämmerung'), findsOneWidget);
    expect(find.text('Rand bis ×1,42'), findsOneWidget);
    expect(find.text('1,8 px'), findsOneWidget);
    expect(find.text('üblich 1,8 px'), findsOneWidget);

    await show({
      'flat': {'source': 'night'},
    });
    expect(find.text('Flat geschätzt'), findsOneWidget);
    await show({
      'flat': {'source': 'none', 'reason': 'noch keine Dämmerung'},
    });
    expect(find.text('kein Flat'), findsOneWidget);
    expect(find.text('noch keine Dämmerung'), findsOneWidget);
    await show({
      'settings': {'flat_correction': 'off'},
      'flat': {'source': 'twilight'},
    });
    expect(find.text('Flat aus'), findsOneWidget);
    // Older agents: no flat line, no star size.
    await show({
      'sky': {'stars': 212},
    });
    expect(find.byKey(const Key('flat-line')), findsNothing);
    expect(find.byKey(const Key('sky-hfr')), findsNothing);
    // Without a usual value yet; and far above it.
    await show({
      'sky': {'hfr': 2.0},
    });
    expect(find.text('kleiner ist schärfer'), findsOneWidget);
    await show({
      'sky': {'hfr': 3.0},
    }, usual: 1.8);
    final value = tester.widget<Text>(find.text('3,0 px'));
    expect(value.style?.color, isNotNull);
  });

  testWidgets('satellites on the globe (app 1.5.0)', (tester) async {
    final asked = <String>[];
    final hub = MockClient((request) async {
      asked.add(request.url.path);
      if (request.url.path.endsWith('/globe')) {
        return http.Response(
          jsonEncode({
            'at': '2026-10-19T04:33:08+00:00',
            'camera': [0.6229, 0.1142, 0.7739],
            'sun': [-0.3, 0.8, -0.2],
            'loaded': true,
            'satellites': [
              {
                'norad': 25544,
                'name': 'Raumstation ISS',
                'now': [0.6629, 0.1215, 0.8237],
                'track': [
                  [0.60, 0.30, 0.83],
                  [0.6629, 0.1215, 0.8237],
                  [0.70, -0.10, 0.80],
                ],
                'up': true,
                'altitude': 80.2,
                'azimuth': 160.0,
                'height_km': 418,
                'sunlit': true,
                'naked_eye': true,
              },
              {
                'norad': 1,
                'name': 'Fern',
                'now': [-1.1, 0.0, 0.0],
                'track': <Object>[],
                'up': false,
                'altitude': null,
                'azimuth': null,
                'height_km': null,
                'sunlit': false,
                'naked_eye': false,
              },
            ],
          }),
          200,
        );
      }
      return http.Response(
        jsonEncode({
          'located': true,
          'loaded': true,
          'now': <Object>[],
          'passes': <Object>[],
        }),
        200,
      );
    });
    final client = HubClient(
      baseUrl: 'https://hub.example',
      token: 't',
      httpClient: hub,
    );
    await tester.pumpWidget(
      _host(SatellitesCard(client: client, cameraId: 'cam1')),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('Erdkugel'));
    await tester.pumpAndSettle();
    expect(asked.last, '/api/v1/cameras/cam1/satellites/globe');
    expect(find.byKey(const Key('satellite-globe')), findsOneWidget);
    expect(find.text('Sichtbar'), findsNothing); // the list's filters
    // The globe is centred on the camera; the ISS stands just above it.
    final globe = tester.widget<Globe>(
      find.byKey(const Key('satellite-globe')),
    );
    expect(globe.dots, hasLength(2));
    expect(globe.tracks, hasLength(1));
    globe.onTapDot!(0);
    await tester.pump();
    expect(
      find.textContaining('Raumstation ISS · 80° S · 418 km'),
      findsOneWidget,
    );
    await tester.tap(find.text('Liste'));
    await tester.pumpAndSettle();
    expect(find.text('Sichtbar'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  test('a point in orbit hides behind the Earth only', () {
    final p = GlobeProjection(0, 0, Offset.zero, 100);
    expect(p.projectAbove(0, 0, 1.1), isNotNull); // in front
    expect(p.projectAbove(0, 180, 1.1), isNull); // straight behind
    // Behind, but beyond the rim: seen past the Earth's edge.
    expect(p.projectAbove(0, 100, 1.1), isNotNull);
    final dot = GlobeDot.ecef((0.0, 0.0, 1.1), Sky.aurora);
    expect(dot.lat, closeTo(90, 1e-9));
    expect(dot.r, closeTo(1.1, 1e-9));
  });
}
