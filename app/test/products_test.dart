import 'dart:convert';
import 'dart:io';

import 'package:allskyhub_app/api/hub_client.dart';
import 'package:allskyhub_app/screens/gallery_screens.dart';
import 'package:allskyhub_app/screens/product_screens.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

import 'hub_client_test.dart' show cameraJson;

const productsJson = [
  {
    'kind': 'keogram',
    'name': 'keogram.jpg',
    'content_type': 'image/jpeg',
    'size': 300000,
    'duration_s': null,
    'has_full': true,
    'has_thumb': true,
    'pending': false,
  },
  {
    'kind': 'timelapse',
    'name': 'timelapse.mp4',
    'content_type': 'video/mp4',
    'size': 250 * 1024 * 1024,
    'duration_s': 95.4,
    'has_full': false,
    'has_thumb': true,
    'pending': false,
  },
];

/// A hub whose timelapse arrives after `readyAfter` requests.
class FakeHub {
  FakeHub({this.readyAfter = 2});

  final int readyAfter;
  int videoRequests = 0;

  HubClient get client => HubClient(
    baseUrl: 'https://hub.example',
    token: 'tok',
    httpClient: MockClient((request) async {
      final path = request.url.path;
      if (path.endsWith('/nights')) {
        return http.Response(
          jsonEncode([
            {
              'night_id': '20261006',
              'frames': 0,
              'first': null,
              'last': null,
              'products': 2,
            },
          ]),
          200,
        );
      }
      if (path.endsWith('/frames')) return http.Response('[]', 200);
      if (path.endsWith('/products')) {
        return http.Response(jsonEncode(productsJson), 200);
      }
      if (path.endsWith('/timelapse.mp4') &&
          request.url.queryParameters.isEmpty) {
        videoRequests++;
        return videoRequests > readyAfter
            ? http.Response(
                'video',
                200,
                headers: {'content-type': 'video/mp4'},
              )
            : http.Response('{"status": "requested"}', 202);
      }
      return http.Response('', 404);
    }),
  );
}

void main() {
  test(
    'client parses products and asks for missing ones without downloading',
    () async {
      final hub = FakeHub(readyAfter: 1);
      final client = hub.client;
      final products = await client.products('cam', '20261006');
      expect(products.map((p) => p.kind), ['keogram', 'timelapse']);
      expect(products.last.isVideo, isTrue);
      expect(products.last.durationS, 95.4);
      expect(
        await client.ensureProduct('cam', '20261006', 'timelapse.mp4'),
        isFalse,
      );
      expect(
        await client.ensureProduct('cam', '20261006', 'timelapse.mp4'),
        isTrue,
      );
      expect(
        client
            .productUrl('cam', '20261006', 'keogram.jpg', thumb: true)
            .toString(),
        'https://hub.example/api/v1/cameras/cam/products/20261006/keogram.jpg?variant=thumb',
      );
    },
  );

  test('fetcher polls until the hub has the product', () async {
    final hub = FakeHub(readyAfter: 2);
    final fetcher = ProductFetcher(
      hub.client,
      'cam',
      '20261006',
      'timelapse.mp4',
      interval: Duration.zero,
    );
    expect(await fetcher.run(), isTrue);
    expect(hub.videoRequests, 3);
  });

  test('formatting', () {
    expect(formatSize(250 * 1024 * 1024), '250.0 MB');
    expect(formatSize(300000), '293 KB');
    expect(formatDuration(95.4), '1:35');
    final productsOnly = Night.fromJson({
      'night_id': '20261006',
      'frames': 0,
      'first': null,
      'last': null,
      'products': 3,
    });
    expect(nightSubtitle(productsOnly), '3 Produkte');
  });

  testWidgets('a product the hub has is shared from a file (roadmap R7)', (
    tester,
  ) async {
    final shared = <(String, String, String)>[];
    final client = HubClient(
      baseUrl: 'https://hub.example',
      token: 'tok',
      httpClient: MockClient((request) async {
        expect(request.url.path, endsWith('/products/20261006/deepstack.jpg'));
        return http.Response.bytes([1, 2, 3], 200);
      }),
    );
    await tester.pumpWidget(
      MaterialApp(
        home: ProductImageScreen(
          client: client,
          cameraId: 'cam',
          nightId: '20261006',
          product: Product(
            kind: 'deepstack',
            name: 'deepstack.jpg',
            contentType: 'image/jpeg',
            size: 3,
            hasFull: true,
            hasThumb: true,
            pending: false,
          ),
          share: (path, mime, origin) async => shared.add((
            path.split(Platform.pathSeparator).last,
            File(path).readAsBytesSync().join(','),
            mime,
          )),
        ),
      ),
    );
    await tester.pump();
    expect(find.text('Milchstraße (Tiefenstapel)'), findsOneWidget);
    await tester.runAsync(() async {
      await tester.tap(find.byKey(const Key('share-product')));
      for (var i = 0; i < 100 && shared.isEmpty; i++) {
        await Future<void>.delayed(const Duration(milliseconds: 20));
      }
    });
    expect(shared, [('deepstack-20261006.jpg', '1,2,3', 'image/jpeg')]);
  });

  Future<void> openStack(WidgetTester tester, http.Response sights) async {
    await tester.pumpWidget(
      MaterialApp(
        home: ProductImageScreen(
          client: HubClient(
            baseUrl: 'https://hub.example',
            token: 'tok',
            httpClient: MockClient((request) async {
              expect(
                request.url.path,
                endsWith('/cameras/cam/nights/20261006/sights'),
              );
              return sights;
            }),
          ),
          cameraId: 'cam',
          nightId: '20261006',
          product: Product(
            kind: 'deepstack',
            name: 'deepstack.jpg',
            contentType: 'image/jpeg',
            size: 3,
            hasFull: true,
            hasThumb: true,
            pending: false,
          ),
        ),
      ),
    );
    await tester.pump();
    await tester.pump();
  }

  testWidgets('the Milky Way picture says what it shows (SPEC §5.2)', (
    tester,
  ) async {
    final body = jsonEncode({
      'side': 1000,
      'lines': [
        [300, 300.5, 400, 350],
      ],
      'rings': [
        {'x': 320, 'y': 410, 'r': 13.5, 'faint': false},
        {'x': 460, 'y': 320, 'r': 9, 'faint': true},
      ],
      'labels': [
        for (final (css, anchor) in [
          ('sight-name', 'start'),
          ('sight-name faint', 'end'),
          ('sight-star', 'middle'),
          ('sight-con', 'middle'),
        ])
          {
            'x': 340,
            'y': 410,
            'size': 15,
            'text': 'M31',
            'css': css,
            'anchor': anchor,
          },
      ],
      'finds': [
        {
          'name': 'M31 Andromedagalaxie',
          'kind': 'Spiralgalaxie',
          'text': 'Unsere Nachbarin.',
          'clear': true,
        },
        {
          'name': 'M33 Dreiecksgalaxie',
          'kind': 'Spiralgalaxie',
          'text': 'Blass.',
          'clear': false,
        },
      ],
    });
    await openStack(
      tester,
      http.Response(
        body,
        200,
        headers: {'content-type': 'application/json; charset=utf-8'},
      ),
    );
    // The picture as it is, until the switch is on.
    expect(find.byKey(const Key('sights')), findsNothing);
    await tester.tap(find.byKey(const Key('sights-toggle')));
    await tester.pump();
    expect(find.byKey(const Key('sights')), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.tap(find.byKey(const Key('sights-list')));
    await tester.pumpAndSettle();
    expect(find.text('Das ist zu sehen'), findsOneWidget);
    expect(find.text('M31 Andromedagalaxie'), findsOneWidget);
    expect(find.text('Spiralgalaxie · schwach'), findsOneWidget);
  });

  testWidgets('without names the picture has no such buttons', (tester) async {
    await openStack(tester, http.Response('{}', 404));
    expect(find.byKey(const Key('share-product')), findsOneWidget);
    expect(find.byKey(const Key('sights-toggle')), findsNothing);
    expect(find.byKey(const Key('sights-list')), findsNothing);
  });

  test('download streams to the file and fails cleanly', () async {
    final temp = Directory.systemTemp.createTempSync('products-test-');
    addTearDown(() => temp.deleteSync(recursive: true));
    final client = HubClient(
      baseUrl: 'https://hub.example',
      token: 'tok',
      httpClient: MockClient(
        (request) async => request.url.path.endsWith('/a.mp4')
            ? http.Response.bytes(List.filled(100000, 7), 200)
            : http.Response('', 404),
      ),
    );
    final file = File('${temp.path}/a.mp4');
    await client.downloadProduct('cam', '20261006', 'a.mp4', file);
    expect(file.lengthSync(), 100000);
    await expectLater(
      client.downloadProduct(
        'cam',
        '20261006',
        'b.mp4',
        File('${temp.path}/b'),
      ),
      throwsA(isA<HubException>()),
    );
    expect(File('${temp.path}/b').existsSync(), isFalse);
  });

  test('each share gets a fresh folder, the earlier ones go', () async {
    final temp = Directory.systemTemp.createTempSync('products-test-');
    addTearDown(() => temp.deleteSync(recursive: true));
    final other = Directory('${temp.path}/keep')..createSync();
    final first = await shareFolder(temp: temp);
    File('${first.path}/x.mp4').writeAsStringSync('x');
    final second = await shareFolder(temp: temp);
    expect(first.existsSync(), isFalse);
    expect(second.existsSync(), isTrue);
    expect(other.existsSync(), isTrue);
  });

  test('the R7 videos have titles', () {
    expect(productTitles['panorama'], 'Panorama');
    expect(productTitles['starogram'], 'Sternspuren-Video');
  });

  testWidgets(
    'night with only products shows the strip; video waits for the camera',
    (tester) async {
      final hub = FakeHub(readyAfter: 1000);
      await tester.pumpWidget(
        MaterialApp(
          home: NightsScreen(
            client: hub.client,
            camera: Camera.fromJson(cameraJson),
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('2 Produkte'), findsOneWidget);

      await tester.tap(find.text('2 Produkte'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('keogram.jpg')), findsOneWidget);
      expect(
        find.textContaining('Zeitraffer · 1:35 · 250.0 MB'),
        findsOneWidget,
      );

      await tester.tap(find.byKey(const ValueKey('timelapse.mp4')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.textContaining('Wird von der Kamera geholt'), findsOneWidget);
      expect(hub.videoRequests, greaterThan(0));
      await tester.pumpWidget(const SizedBox()); // cancels the polling
      await tester.pump(const Duration(seconds: 4));
    },
  );
}
