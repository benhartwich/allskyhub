// Client for the hub's app API v1 (server/src/allskyhub_server/api/app.py).

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import '../l10n.dart';
import 'late_fireballs.dart';
import 'night_archive.dart';
import 'notify_rules.dart';
import 'test_update.dart';

export 'late_fireballs.dart';
export 'test_update.dart' show TestBuild;

/// Default hub (SPEC §2); self-hosters enter their own URL at login.
const defaultHubUrl = 'https://allskyhub.org';

/// SPEC §6.4 Labels: why a detection is a false positive.
Map<String, String> get labelReasons => {
  'aircraft': tr('Flugzeug', 'aircraft'),
  'satellite': tr('Satellit', 'satellite'),
  'artifact': tr('Bildfehler', 'image artifact'),
  'other': tr('Sonstiges', 'other'),
};

class HubException implements Exception {
  HubException(this.statusCode, this.message);

  final int statusCode;
  final String message;

  bool get unauthorized => statusCode == 401;

  @override
  String toString() => 'HubException($statusCode): $message';
}

/// A camera as the app API returns it.
class Camera {
  Camera({
    required this.id,
    required this.name,
    required this.profile,
    required this.online,
    this.lastSeenAt,
    this.latestImageAt,
    this.status = const {},
    this.frame = const {},
    this.role = 'owner',
    this.settingsSchema = const [],
    this.hfrUsual,
  });

  factory Camera.fromJson(Map<String, dynamic> json) => Camera(
    id: json['id'] as String,
    name: json['name'] as String,
    profile: json['profile'] as String,
    online: json['online'] as bool,
    lastSeenAt: _date(json['last_seen_at']),
    latestImageAt: _date(json['latest_image_at']),
    status: (json['status'] as Map<String, dynamic>?) ?? const {},
    frame: (json['frame'] as Map<String, dynamic>?) ?? const {},
    role: json['role'] as String? ?? 'owner',
    settingsSchema: (json['settings_schema'] as List<dynamic>?) ?? const [],
    hfrUsual: (json['hfr_usual'] as num?)?.toDouble(),
  );

  /// The camera's usual star size in px (draft E, app 1.5.0); null from older hubs or
  /// before three clear nights.
  final double? hfrUsual;

  final String id;
  final String name;
  final String profile;
  final bool online;
  final DateTime? lastSeenAt;
  final DateTime? latestImageAt;

  /// Latest `status` body (SPEC §6.3): mode, exposure_us, gain, sensor_temp_c, ...
  final Map<String, dynamic> status;

  /// Latest `frame` body (SPEC §4.4).
  final Map<String, dynamic> frame;

  /// Roadmap C10: `owner`, or `admin`/`viewer` for a camera shared with this account
  /// (older hubs send nothing: their cameras are all owned).
  final String role;

  /// SPEC §6.9: the form for the settings screen (`settings_schema.dart`); empty from
  /// hubs that do not send it.
  final List<dynamic> settingsSchema;

  bool get isOwner => role == 'owner';
  bool get canChange => role != 'viewer';

  static DateTime? _date(Object? value) =>
      value is String ? DateTime.parse(value) : null;
}

/// A night with archived frames and/or night products (hub app API `/nights`).
class Night {
  Night({
    required this.nightId,
    required this.frames,
    this.first,
    this.last,
    this.products = 0,
    this.events = 0,
    this.sky = 0,
  });

  factory Night.fromJson(Map<String, dynamic> json) => Night(
    nightId: json['night_id'] as String,
    frames: json['frames'] as int,
    first: json['first'] == null
        ? null
        : DateTime.parse(json['first'] as String),
    last: json['last'] == null ? null : DateTime.parse(json['last'] as String),
    products: (json['products'] as int?) ?? 0,
    events: (json['events'] as int?) ?? 0,
    sky: (json['sky'] as int?) ?? 0,
  );

  /// `YYYYMMDD`: the evening the night started (SPEC §4.5).
  final String nightId;
  final int frames;

  /// Time of the first and last archived frame; null for a night with only products.
  final DateTime? first;
  final DateTime? last;

  /// Night products (keogram, startrails, timelapse) announced for this night.
  final int products;

  /// Detections (SPEC §6.4) reported for this night.
  final int events;

  /// Sky measurements (SPEC §6.3 status.sky) for this night.
  final int sky;

  DateTime get evening => DateTime(
    int.parse(nightId.substring(0, 4)),
    int.parse(nightId.substring(4, 6)),
    int.parse(nightId.substring(6, 8)),
  );
}

/// A night product (SPEC §5.2). `pending`: the hub asked the camera for the full file.
class Product {
  Product({
    required this.kind,
    required this.name,
    required this.contentType,
    required this.size,
    required this.hasFull,
    required this.hasThumb,
    required this.pending,
    this.durationS,
  });

  factory Product.fromJson(Map<String, dynamic> json) => Product(
    kind: json['kind'] as String,
    name: json['name'] as String,
    contentType: json['content_type'] as String,
    size: json['size'] as int,
    durationS: (json['duration_s'] as num?)?.toDouble(),
    hasFull: json['has_full'] as bool,
    hasThumb: json['has_thumb'] as bool,
    pending: json['pending'] as bool,
  );

  /// `keogram`, `startrails`, `timelapse`, `deepstack`, `panorama`, `starogram` …
  final String kind;
  final String name;
  final String contentType;
  final int size;
  final double? durationS;
  final bool hasFull;
  final bool hasThumb;
  final bool pending;

  bool get isVideo => contentType == 'video/mp4';
}

/// One Milky Way picture (deep stack) of a camera, with what it shows in a few words.
class MilkyWayPicture {
  MilkyWayPicture({
    required this.nightId,
    required this.frames,
    required this.finds,
    required this.more,
    required this.product,
  });

  factory MilkyWayPicture.fromJson(Map<String, dynamic> json) =>
      MilkyWayPicture(
        nightId: json['night_id'] as String,
        frames: json['frames'] as int?,
        finds: (json['finds'] as List<dynamic>).cast<String>(),
        more: json['more'] as int,
        product: Product.fromJson(json['product'] as Map<String, dynamic>),
      );

  final String nightId;

  /// Null when it was stacked on the camera.
  final int? frames;

  /// The clear finds the hub names; `more` counts the others, the faint ones too.
  final List<String> finds;
  final int more;
  final Product product;
}

/// What a night's Milky Way picture shows (SPEC §5.2 "What it shows"), placed by the hub on
/// a square of `side` units.
class NightSights {
  NightSights({
    required this.side,
    required this.lines,
    required this.rings,
    required this.labels,
    required this.finds,
  });

  factory NightSights.fromJson(Map<String, dynamic> json) => NightSights(
    side: (json['side'] as num).toDouble(),
    lines: [
      for (final l in json['lines'] as List<dynamic>)
        [for (final v in l as List<dynamic>) (v as num).toDouble()],
    ],
    rings: [
      for (final r
          in (json['rings'] as List<dynamic>).cast<Map<String, dynamic>>())
        SightRing(
          (r['x'] as num).toDouble(),
          (r['y'] as num).toDouble(),
          (r['r'] as num).toDouble(),
          faint: r['faint'] as bool,
        ),
    ],
    labels: [
      for (final l
          in (json['labels'] as List<dynamic>).cast<Map<String, dynamic>>())
        SightLabel(
          (l['x'] as num).toDouble(),
          (l['y'] as num).toDouble(),
          size: (l['size'] as num).toDouble(),
          text: l['text'] as String,
          css: l['css'] as String,
          anchor: l['anchor'] as String,
        ),
    ],
    finds: [
      for (final f
          in (json['finds'] as List<dynamic>).cast<Map<String, dynamic>>())
        SightFind(
          name: f['name'] as String,
          kind: f['kind'] as String,
          text: f['text'] as String,
          clear: f['clear'] as bool,
        ),
    ],
  );

  final double side;

  /// Pieces of the constellations' lines: x, y, x, y.
  final List<List<double>> lines;
  final List<SightRing> rings;
  final List<SightLabel> labels;
  final List<SightFind> finds;
}

class SightRing {
  SightRing(this.x, this.y, this.r, {required this.faint});

  final double x;
  final double y;
  final double r;
  final bool faint;
}

class SightLabel {
  SightLabel(
    this.x,
    this.y, {
    required this.size,
    required this.text,
    required this.css,
    required this.anchor,
  });

  final double x;
  final double y;
  final double size;
  final String text;

  /// `sight-name` (with `faint`), `sight-star` or `sight-con`, as on the website.
  final String css;

  /// `start`, `middle` or `end` of the text lies at `x`.
  final String anchor;

  bool get isFind => css.startsWith('sight-name');
  bool get isStar => css == 'sight-star';
  bool get isFaint => css.contains('faint');
}

class SightFind {
  SightFind({
    required this.name,
    required this.kind,
    required this.text,
    required this.clear,
  });

  final String name;
  final String kind;
  final String text;
  final bool clear;
}

/// An archived frame (SPEC §4.4). Without `hasFull` only the thumbnail is left.
class FrameItem {
  FrameItem({
    required this.name,
    required this.capturedAt,
    required this.mode,
    required this.exposureUs,
    required this.gain,
    required this.sunElevation,
    required this.hasFull,
    this.hdr = false,
  });

  factory FrameItem.fromJson(Map<String, dynamic> json) => FrameItem(
    name: json['name'] as String,
    capturedAt: DateTime.parse(json['captured_at'] as String),
    mode: json['mode'] as String,
    exposureUs: json['exposure_us'] as int,
    gain: (json['gain'] as num).toDouble(),
    sunElevation: (json['sun_elevation'] as num).toDouble(),
    hasFull: json['has_full'] as bool,
    hdr: json['hdr'] as bool? ?? false,
  );

  final String name;
  final DateTime capturedAt;
  final String mode;
  final int exposureUs;
  final double gain;
  final double sunElevation;
  final bool hasFull;

  /// SPEC §4.13: fused with short exposures around the moon (older hubs: false).
  final bool hdr;
}

/// One sky measurement (SPEC §6.3): null where the camera could not judge (day, dusk).
class SkySample {
  SkySample({required this.at, this.cloudCover, this.sqmMag, this.stars});

  factory SkySample.fromJson(Map<String, dynamic> json) => SkySample(
    at: DateTime.parse(json['at'] as String),
    cloudCover: (json['cloud_cover'] as num?)?.toDouble(),
    sqmMag: (json['sqm_mag'] as num?)?.toDouble(),
    stars: json['stars'] as int?,
  );

  final DateTime at;

  /// 0..1
  final double? cloudCover;

  /// mag/arcsec², approximate until calibrated.
  final double? sqmMag;
  final int? stars;
}

/// A detection reported by the camera (SPEC §6.4).
class SkyEvent {
  SkyEvent({
    required this.id,
    required this.nightId,
    required this.kind,
    required this.start,
    required this.end,
    required this.confidence,
    required this.hasImage,
    required this.hasThumb,
    required this.hasFull,
    this.data = const {},
    this.label,
    this.labelReason,
    this.labelAuto = false,
    this.labelDetail,
    this.imageRev = 1,
  });

  factory SkyEvent.fromJson(Map<String, dynamic> json) => SkyEvent(
    id: json['id'] as String,
    nightId: json['night_id'] as String,
    kind: json['kind'] as String,
    start: DateTime.parse(json['start'] as String),
    end: DateTime.parse(json['end'] as String),
    confidence: (json['confidence'] as num).toDouble(),
    hasImage: json['has_image'] as bool,
    hasThumb: json['has_thumb'] as bool,
    hasFull: json['has_full'] as bool,
    data: (json['data'] as Map<String, dynamic>?) ?? const {},
    label: json['label'] as String?,
    labelReason: json['label_reason'] as String?,
    labelAuto: json['label_auto'] as bool? ?? false,
    labelDetail: json['label_detail'] as String?,
    imageRev: (json['image_rev'] as int?) ?? 1,
  );

  final String id;
  final String nightId;

  /// meteor, lightning, aurora, nlc, satellite, clouds, sky_quality
  final String kind;
  final DateTime start;
  final DateTime end;
  final double confidence;
  final bool hasImage;
  final bool hasThumb;
  final bool hasFull;
  final Map<String, dynamic> data;

  /// The owner's verdict: "confirmed", "false_positive" or null.
  final String? label;

  /// Why it is a false positive (SPEC §6.4 Labels): aircraft, satellite, artifact, other.
  final String? labelReason;

  /// Set by a matcher (SPEC §7.8: an aircraft), not by a person; [labelDetail] names it.
  final bool labelAuto;
  final String? labelDetail;

  /// SPEC §6.4: revision of a replaceable picture (a growing aurora); part of image URLs.
  final int imageRev;

  /// An episode (aurora, NLC) that is still going on.
  bool get ongoing => data['ongoing'] == true;
}

class HubClient {
  HubClient({required this.baseUrl, http.Client? httpClient, this.token})
    : _http = httpClient ?? http.Client();

  final String baseUrl;
  final http.Client _http;
  String? token;

  Map<String, String> get authHeaders =>
      token == null ? const {} : {'Authorization': 'Bearer $token'};

  Uri _uri(String path, [Map<String, String>? query]) =>
      Uri.parse(baseUrl).replace(path: '/api/v1$path', queryParameters: query);

  Future<dynamic> _send(String method, String path, {Object? body}) =>
      _sendUri(method, _uri(path), body: body);

  Future<dynamic> _sendUri(String method, Uri uri, {Object? body}) async {
    final request = http.Request(method, uri)
      ..headers.addAll(authHeaders)
      ..headers['Accept'] = 'application/json'
      ..headers['Accept-Language'] = appLocale.languageCode;
    if (body != null) {
      request.headers['Content-Type'] = 'application/json';
      request.body = jsonEncode(body);
    }
    final response = await http.Response.fromStream(await _http.send(request));
    if (response.statusCode >= 400) {
      var message = response.reasonPhrase ?? 'error';
      try {
        message = (jsonDecode(response.body) as Map<String, dynamic>)['detail']
            .toString();
      } on FormatException {
        // Not JSON (e.g. a proxy error page): keep the reason phrase.
      }
      throw HubException(response.statusCode, message);
    }
    if (response.body.isEmpty) return null;
    return jsonDecode(utf8.decode(response.bodyBytes));
  }

  /// A form with files (a photo); errors as in [_sendUri].
  Future<dynamic> _sendMultipart(http.MultipartRequest request) async {
    request.headers
      ..addAll(authHeaders)
      ..['Accept'] = 'application/json'
      ..['Accept-Language'] = appLocale.languageCode;
    final response = await http.Response.fromStream(await _http.send(request));
    if (response.statusCode >= 400) {
      var message = response.reasonPhrase ?? 'error';
      try {
        message = (jsonDecode(response.body) as Map<String, dynamic>)['detail']
            .toString();
      } on FormatException {
        // keep the reason phrase
      }
      throw HubException(response.statusCode, message);
    }
    if (response.body.isEmpty) return null;
    return jsonDecode(utf8.decode(response.bodyBytes));
  }

  /// Signs in and keeps the token on this client; returns it for storage.
  Future<String> login(
    String email,
    String password, {
    String label = '',
  }) async {
    final json = await _send(
      'POST',
      '/auth/login',
      body: {'email': email, 'password': password, 'label': label},
    );
    token = (json as Map<String, dynamic>)['access_token'] as String;
    return token!;
  }

  Future<void> logout() async {
    await _send('POST', '/auth/logout');
    token = null;
  }

  /// Roadmap #10: needs the current password; signs out the web and every other app.
  /// SPEC §6.5 set_settings: only the given keys change; the hub waits for the camera's
  /// answer. Throws a [HubException] with a German message (400 rejected, 409 offline, 504).
  Future<void> updateCameraSettings(
    String cameraId,
    Map<String, Object?> changes,
  ) => _send('PUT', '/cameras/$cameraId/settings', body: changes);

  /// Retention of detections and the notifications (roadmap #6, #15, C1–C3).
  Future<AccountSettings> accountSettings() async => AccountSettings.fromJson(
    await _send('GET', '/account/settings') as Map<String, dynamic>,
  );

  /// Only the given keys change (e.g. `{'event_keep_days': 90}`).
  Future<AccountSettings> updateAccountSettings(
    Map<String, Object> changes,
  ) async => AccountSettings.fromJson(
    await _send('PUT', '/account/settings', body: changes)
        as Map<String, dynamic>,
  );

  Future<void> changePassword(String current, String newPassword) => _send(
    'POST',
    '/account/password',
    body: {'current': current, 'new': newPassword},
  );

  /// Roadmap #10: deletes the account, unpairs its cameras and removes their images.
  Future<void> deleteAccount(String password) async {
    await _send('POST', '/account/delete', body: {'password': password});
    token = null;
  }

  Future<List<Camera>> cameras() async {
    final json = await _send('GET', '/cameras') as List<dynamic>;
    return [for (final c in json) Camera.fromJson(c as Map<String, dynamic>)];
  }

  Future<Camera> camera(String id) async => Camera.fromJson(
    await _send('GET', '/cameras/$id') as Map<String, dynamic>,
  );

  /// SPEC §6.2 step 3: binds the camera with its pairing code to this account.
  Future<Camera> claim(String code, {String name = ''}) async =>
      Camera.fromJson(
        await _send(
              'POST',
              '/cameras/claim',
              body: {'code': code, 'name': name},
            )
            as Map<String, dynamic>,
      );

  Future<void> remove(String id) => _send('DELETE', '/cameras/$id');

  /// Roadmap C10: the accounts a camera is shared with (owner only).
  Future<List<Member>> members(String cameraId) async =>
      _members(await _send('GET', '/cameras/$cameraId/members'));

  /// Adds an existing account or changes its role (`viewer`, `admin`); throws a
  /// [HubException] with a German message for unknown addresses.
  Future<List<Member>> share(
    String cameraId,
    String email, {
    String role = 'viewer',
  }) async => _members(
    await _send(
      'POST',
      '/cameras/$cameraId/members',
      body: {'email': email, 'role': role},
    ),
  );

  /// The owner removes someone, or a member leaves with their own id ([myId]).
  Future<void> unshare(String cameraId, String userId) =>
      _send('DELETE', '/cameras/$cameraId/members/$userId');

  Future<String> myId() async =>
      (await _send('GET', '/account/me') as Map<String, dynamic>)['user_id']
          as String;

  static List<Member> _members(Object? json) => [
    for (final m in json! as List<dynamic>)
      Member.fromJson(m as Map<String, dynamic>),
  ];

  /// Audit L2: whether the camera takes part in the network of other owners' cameras
  /// (owner only).
  Future<bool> network(String cameraId) async =>
      (await _send('GET', '/cameras/$cameraId/network')
              as Map<String, dynamic>)['network']
          as bool;

  Future<bool> setNetwork(String cameraId, bool on) async =>
      (await _send('PUT', '/cameras/$cameraId/network', body: {'network': on})
              as Map<String, dynamic>)['network']
          as bool;

  /// Roadmap N6: a read-only key for the home-screen widget; replaces an older one.
  /// The iPhone's widget has a key of its own ([ios]), beside an Android phone's.
  Future<String> widgetKey(String cameraId, {bool ios = false}) async {
    Future<String> ask([Map<String, String>? query]) async =>
        (await _sendUri('POST', _uri('/cameras/$cameraId/widget', query))
                as Map<String, dynamic>)['token']
            as String;
    if (!ios) return ask();
    try {
      return await ask({'purpose': 'widget_ios'});
    } on HubException catch (e) {
      // A hub from before the iPhone widget knows only the shared key.
      if (e.statusCode != 400) rethrow;
      return ask();
    }
  }

  /// Roadmap R3: a read-only key for Home Assistant; replaces an older one for Home
  /// Assistant, never the widget's.
  Future<String> homeAssistantKey(String cameraId) async =>
      (await _sendUri(
                'POST',
                _uri('/cameras/$cameraId/widget', {
                  'purpose': 'home_assistant',
                }),
              )
              as Map<String, dynamic>)['token']
          as String;

  /// Roadmap R3: ends Home Assistant's key for this camera (the widget keeps its own).
  Future<void> removeHomeAssistantKey(String cameraId) => _sendUri(
    'DELETE',
    _uri('/cameras/$cameraId/widget', {'purpose': 'home_assistant'}),
  );

  /// Roadmap H5: the camera's Discord channel (owner only).
  Future<DiscordState> discord(String cameraId) async => DiscordState.fromJson(
    await _send('GET', '/cameras/$cameraId/discord') as Map<String, dynamic>,
  );

  /// An empty [webhook] keeps the stored address; a 400 carries a German sentence.
  Future<DiscordState> updateDiscord(
    String cameraId, {
    String webhook = '',
    required List<String> kinds,
    required bool summary,
  }) async => DiscordState.fromJson(
    await _send(
          'PUT',
          '/cameras/$cameraId/discord',
          body: {'webhook': webhook, 'kinds': kinds, 'summary': summary},
        )
        as Map<String, dynamic>,
  );

  Future<DiscordState> removeDiscord(String cameraId) async =>
      DiscordState.fromJson(
        await _send('DELETE', '/cameras/$cameraId/discord')
            as Map<String, dynamic>,
      );

  Future<void> testDiscord(String cameraId) =>
      _send('POST', '/cameras/$cameraId/discord/test');

  /// Roadmap #9, SPEC §6.8: the public sky page and what it shows (owner only).
  Future<PublicState> publicState(String cameraId) async =>
      PublicState.fromJson(
        await _send('GET', '/cameras/$cameraId/public/profile')
            as Map<String, dynamic>,
      );

  /// Switches the page ([enabled]) and/or replaces the whole [profile]; a 422 carries a
  /// German sentence.
  Future<PublicState> updatePublic(
    String cameraId, {
    bool? enabled,
    Map<String, dynamic>? profile,
    bool? onHome,
    bool? milkyWay,
  }) async => PublicState.fromJson(
    await _send(
          'PUT',
          '/cameras/$cameraId/public/profile',
          body: {
            'enabled': ?enabled,
            'profile': ?profile,
            'on_home': ?onHome,
            'milky_way': ?milkyWay,
          },
        )
        as Map<String, dynamic>,
  );

  /// The newest Android test build on the hub, or null (none, or an older hub).
  Future<TestBuild?> testBuild() async {
    final response = await _http.get(
      Uri.parse(baseUrl).replace(path: '/app/android/test.json'),
    );
    if (response.statusCode != 200) return null;
    return TestBuild.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
      baseUrl,
    );
  }

  /// Roadmap C11: the CSV files for science the hub offers.
  Future<List<ExportItem>> exports(String cameraId) async => [
    for (final e
        in await _send('GET', '/cameras/$cameraId/exports') as List<dynamic>)
      ExportItem.fromJson(e as Map<String, dynamic>),
  ];

  Future<Uint8List> exportCsv(String cameraId, String name) async {
    final response = await _http.get(
      _uri('/cameras/$cameraId/exports/$name.csv'),
      headers: authHeaders,
    );
    if (response.statusCode >= 400) {
      throw HubException(response.statusCode, response.reasonPhrase ?? 'error');
    }
    return response.bodyBytes;
  }

  /// Roadmap H4: the objects to choose from (planets, then Messier).
  Future<List<TargetItem>> targets() async => [
    for (final t in await _send('GET', '/targets') as List<dynamic>)
      TargetItem.fromJson(t as Map<String, dynamic>),
  ];

  /// Roadmap H4: is [key] clear now and in the next hours? 409: location unknown.
  Future<TargetPlan> target(String cameraId, String key) async =>
      TargetPlan.fromJson(
        await _sendUri('GET', _uri('/cameras/$cameraId/target', {'key': key}))
            as Map<String, dynamic>,
      );

  /// Roadmap C7: one year in months; [year] 0 is this year.
  Future<YearStats> stats(String cameraId, {int year = 0}) async =>
      YearStats.fromJson(
        await _sendUri(
              'GET',
              _uri('/cameras/$cameraId/stats', {if (year > 0) 'year': '$year'}),
            )
            as Map<String, dynamic>,
      );

  /// The year in review on the web, signed in for two minutes: the app has no browser
  /// session, the hub hands one over (auth/handoff.py).
  Future<Uri> yearReviewLink(String cameraId, int year) async {
    final json =
        await _send('POST', '/cameras/$cameraId/year-review/$year/link')
            as Map<String, dynamic>;
    return Uri.parse(json['url'] as String);
  }

  /// Nights with archived frames, newest first.
  Future<List<Night>> nights(String cameraId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/nights') as List<dynamic>;
    return [for (final n in json) Night.fromJson(n as Map<String, dynamic>)];
  }

  /// Roadmap N13: every night in numbers; a 404 from a hub that does not know it yet.
  Future<NightArchive> nightArchive(String cameraId) async =>
      NightArchive.fromJson(
        await _send('GET', '/cameras/$cameraId/archive')
            as Map<String, dynamic>,
      );

  Future<void> setFavorite(String cameraId, String nightId, bool on) => _send(
    'PUT',
    '/cameras/$cameraId/nights/$nightId/favorite',
    body: {'on': on},
  );

  /// The user's own note on a night; an empty one deletes it.
  Future<void> setNote(String cameraId, String nightId, String text) => _send(
    'PUT',
    '/cameras/$cameraId/nights/$nightId/note',
    body: {'text': text},
  );

  /// Archived frames of one night, oldest first.
  Future<List<FrameItem>> frames(String cameraId, String nightId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/nights/$nightId/frames')
            as List<dynamic>;
    return [
      for (final f in json) FrameItem.fromJson(f as Map<String, dynamic>),
    ];
  }

  Future<List<Product>> products(String cameraId, String nightId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/nights/$nightId/products')
            as List<dynamic>;
    return [for (final p in json) Product.fromJson(p as Map<String, dynamic>)];
  }

  /// The camera's Milky Way pictures, newest first.
  Future<List<MilkyWayPicture>> milkyWay(String cameraId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/milkyway') as List<dynamic>;
    return [
      for (final p in json) MilkyWayPicture.fromJson(p as Map<String, dynamic>),
    ];
  }

  /// Null when nothing was named in the picture, or the hub is older than this.
  Future<NightSights?> sights(String cameraId, String nightId) async {
    try {
      return NightSights.fromJson(
        await _send('GET', '/cameras/$cameraId/nights/$nightId/sights')
            as Map<String, dynamic>,
      );
    } on HubException catch (e) {
      if (e.statusCode == 404) return null;
      rethrow;
    }
  }

  Uri productUrl(
    String cameraId,
    String nightId,
    String name, {
    bool thumb = false,
  }) => _uri(
    '/cameras/$cameraId/products/$nightId/$name',
    thumb ? {'variant': 'thumb'} : null,
  );

  /// The full product written to `dest` piece by piece, for sharing (roadmap R6/R7): a
  /// night video can be hundreds of MB, so it never sits in memory whole. The hub must
  /// have it already (`ensureProduct`).
  Future<void> downloadProduct(
    String cameraId,
    String nightId,
    String name,
    File dest,
  ) async {
    final request = http.Request('GET', productUrl(cameraId, nightId, name))
      ..headers.addAll(authHeaders);
    final response = await _http.send(request);
    if (response.statusCode != 200) {
      unawaited(response.stream.listen(null).cancel());
      throw HubException(response.statusCode, response.reasonPhrase ?? 'error');
    }
    final sink = dest.openWrite();
    try {
      await response.stream.pipe(sink);
    } on Object {
      await sink.close();
      if (dest.existsSync()) dest.deleteSync();
      rethrow;
    }
  }

  /// Make sure the hub has the full product: true when it is there, false while the hub
  /// fetches it from the camera (202). Never downloads the file itself.
  Future<bool> ensureProduct(String cameraId, String nightId, String name) =>
      _ensure(productUrl(cameraId, nightId, name));

  /// Make sure the hub has a file it fetches from the camera on demand: true when it is
  /// there, false while the hub fetches it (202). Never downloads the file itself.
  Future<bool> _ensure(Uri url) async {
    final request = http.Request('GET', url)..headers.addAll(authHeaders);
    final response = await _http.send(request);
    // Only the status matters; drop the body (it may be a long video).
    unawaited(response.stream.listen(null).cancel());
    if (response.statusCode == 200 || response.statusCode == 206) return true;
    if (response.statusCode == 202) return false;
    throw HubException(response.statusCode, response.reasonPhrase ?? 'error');
  }

  /// Newest detections across nights; page with [before] (the last item's start).
  Future<List<SkyEvent>> events(
    String cameraId, {
    DateTime? before,
    int limit = 50,
    bool hideFalse = false,
  }) async {
    final query = {
      'limit': '$limit',
      if (hideFalse) 'hide_false': 'true',
      if (before != null) 'before': before.toUtc().toIso8601String(),
    };
    final uri = _uri('/cameras/$cameraId/events', query);
    final json = await _sendUri('GET', uri) as List<dynamic>;
    return [for (final e in json) SkyEvent.fromJson(e as Map<String, dynamic>)];
  }

  /// Health, "Heute Nacht" and last night (roadmap C1, C3, C14) for the camera screen.
  /// Roadmap N6: directions above the camera now, for the sky view.
  Future<SkyViewData> skyView(String cameraId) async => SkyViewData.fromJson(
    await _send('GET', '/cameras/$cameraId/sky-view') as Map<String, dynamic>,
  );

  /// Drafts 1 and 5: what the live image can show, at the latest image's time, in pixels
  /// of the camera's frame (empty without a lens, a place or an image; older hubs 404).
  Future<SkyOverlay?> skyOverlay(String cameraId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/sky-overlay')
            as Map<String, dynamic>;
    return json.isEmpty ? null : SkyOverlay.fromJson(json);
  }

  /// Draft 5: the bright satellites now (`jetzt`, `oben`) or tonight (`nacht`).
  Future<SatelliteView> satellites(String cameraId, String filter) async =>
      SatelliteView.fromJson(
        await _sendUri(
              'GET',
              _uri('/cameras/$cameraId/satellites', {'f': filter}),
            )
            as Map<String, dynamic>,
      );

  /// Draft D (app 1.5.0): the bright satellites around the Earth for the globe.
  Future<SatelliteGlobe> satelliteGlobe(String cameraId) async =>
      SatelliteGlobe.fromJson(
        await _send('GET', '/cameras/$cameraId/satellites/globe')
            as Map<String, dynamic>,
      );

  Future<Overview> overview(String cameraId) async => Overview.fromJson(
    await _send('GET', '/cameras/$cameraId/overview') as Map<String, dynamic>,
  );

  /// Measurements for the charts: one night (`YYYYMMDD`), the last [hours] (24, 72,
  /// 168, 720), or by default the newest night with sky data.
  Future<SeriesData> series(
    String cameraId, {
    String? night,
    int? hours,
  }) async {
    final query = {'night': ?night, if (hours != null) 'hours': '$hours'};
    final uri = _uri('/cameras/$cameraId/series', query.isEmpty ? null : query);
    return SeriesData.fromJson(
      await _sendUri('GET', uri) as Map<String, dynamic>,
    );
  }

  Future<List<SkySample>> nightSky(String cameraId, String nightId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/nights/$nightId/sky')
            as List<dynamic>;
    return [
      for (final x in json) SkySample.fromJson(x as Map<String, dynamic>),
    ];
  }

  Future<List<SkyEvent>> nightEvents(String cameraId, String nightId) async {
    final json =
        await _send('GET', '/cameras/$cameraId/nights/$nightId/events')
            as List<dynamic>;
    return [for (final e in json) SkyEvent.fromJson(e as Map<String, dynamic>)];
  }

  Uri eventImageUrl(String cameraId, SkyEvent event, {bool thumb = false}) =>
      _uri('/cameras/$cameraId/events/${event.nightId}/${event.id}/image', {
        if (thumb) 'variant': 'thumb',
        'v': '${event.imageRev}',
      });

  /// The owner's verdict: "confirmed", "false_positive" ("kein Meteor") or null to clear.
  /// [reason] only with `false_positive` (see [labelReasons]).
  Future<SkyEvent> labelEvent(
    String cameraId,
    SkyEvent event,
    String? label, {
    String? reason,
  }) async => SkyEvent.fromJson(
    await _send(
          'PUT',
          '/cameras/$cameraId/events/${event.nightId}/${event.id}/label',
          body: {'label': label, 'reason': ?reason},
        )
        as Map<String, dynamic>,
  );

  Future<bool> ensureEventImage(String cameraId, SkyEvent event) =>
      _ensure(eventImageUrl(cameraId, event));

  Uri frameUrl(
    String cameraId,
    String nightId,
    String name, {
    bool thumb = false,
  }) => _uri(
    '/cameras/$cameraId/frames/$nightId/$name/${thumb ? 'thumb' : 'full'}.jpg',
  );

  /// Make sure the hub has the full frame: true when it is there, false while the hub
  /// fetches it from the camera (202); a HubException (404) when the camera is offline
  /// or no longer has it. Never downloads the file itself.
  Future<bool> ensureFrame(String cameraId, String nightId, String name) =>
      _ensure(frameUrl(cameraId, nightId, name));

  /// URL of the latest image; `live` asks the hub for every frame (SPEC §6.5).
  Uri imageUrl(String id, {bool thumb = false, bool live = false, int? bust}) =>
      _uri('/cameras/$id/image/${thumb ? 'thumb' : 'full'}.jpg', {
        if (live) 'live': 'true',
        if (bust != null) 't': '$bust',
      });
}

/// Per-account settings from `GET /account/settings`. Notification switches the hub does
/// not know (older hub) are missing from [notify].
class AccountSettings {
  AccountSettings.fromJson(Map<String, dynamic> json)
    : keepDays = json['event_keep_days'] as int,
      pushAvailable = json['push_available'] as bool? ?? false,
      mailAvailable = json['mail_available'] as bool? ?? false,
      kind = json['kind'] as String? ?? 'owner',
      notify = {
        for (final key in notifyKeys)
          if (json[key] is bool) key: json[key] as bool,
      };

  static const notifyKeys = [
    'notify_events',
    'notify_offline',
    'notify_aurora',
    'notify_summary',
    'notify_tonight',
    'notify_fireball',
    'notify_rain',
    'notify_by_mail',
  ];

  final int keepDays;
  final bool pushAvailable;
  final bool mailAvailable;

  /// `owner`, or `reporter`: an account only for reporting the sky brightness, which
  /// cannot pair cameras.
  final String kind;
  final Map<String, bool> notify;
}

DateTime? _optionalDate(Object? value) =>
    value is String ? DateTime.parse(value) : null;

class HealthItem {
  HealthItem.fromJson(Map<String, dynamic> json)
    : level = json['level'] as String,
      text = json['text'] as String;

  final String level; // "warn" or "error"
  final String text;
}

class TonightHour {
  TonightHour.fromJson(Map<String, dynamic> json)
    : at = DateTime.parse(json['at'] as String),
      clouds = json['clouds'] as int?,
      moonUp = json['moon_up'] as bool,
      good = json['good'] as bool;

  final DateTime at;
  final int? clouds;
  final bool moonUp;
  final bool good;
}

class Tonight {
  Tonight.fromJson(Map<String, dynamic> json)
    : summary = json['summary'] as String,
      sunset = _optionalDate(json['sunset']),
      dusk = _optionalDate(json['dusk']),
      dawn = _optionalDate(json['dawn']),
      sunrise = _optionalDate(json['sunrise']),
      moonrise = _optionalDate(json['moonrise']),
      moonset = _optionalDate(json['moonset']),
      moonIllumination = (json['moon_illumination'] as num).toDouble(),
      moonPhase = json['moon_phase'] as String,
      hours = [
        for (final h in json['hours'] as List<dynamic>)
          TonightHour.fromJson(h as Map<String, dynamic>),
      ];

  final String summary;
  final DateTime? sunset, dusk, dawn, sunrise, moonrise, moonset;
  final double moonIllumination;
  final String moonPhase;
  final List<TonightHour> hours;
}

class Overview {
  Overview.fromJson(Map<String, dynamic> json)
    : online = json['online'] as bool,
      health = [
        for (final h in json['health'] as List<dynamic>)
          HealthItem.fromJson(h as Map<String, dynamic>),
      ],
      tonight = json['tonight'] == null
          ? null
          : Tonight.fromJson(json['tonight'] as Map<String, dynamic>),
      lastNight =
          (json['last_night'] as Map<String, dynamic>?)?['line'] as String?,
      lastNightId =
          (json['last_night'] as Map<String, dynamic>?)?['night_id'] as String?,
      nowcast = json['nowcast'] == null
          ? null
          : Nowcast.fromJson(json['nowcast'] as Map<String, dynamic>);

  final bool online;
  final List<HealthItem> health;
  final Tonight? tonight;
  final String? lastNight;
  final String? lastNightId;
  final Nowcast? nowcast;
}

/// Roadmap N4: clouds in the next hour from the camera and its neighbours.
class Nowcast {
  Nowcast.fromJson(Map<String, dynamic> json)
    : cover = (json['cover'] as num).toDouble(),
      summary = json['summary'] as String,
      wind = json['wind'] as String,
      steps = [
        for (final s in json['steps'] as List<dynamic>)
          (
            minutes: (s as Map<String, dynamic>)['minutes'] as int,
            cover: (s['cover'] as num).toDouble(),
            label: s['label'] as String,
          ),
      ];

  final double cover;
  final String summary;
  final String wind;
  final List<({int minutes, double cover, String label})> steps;
}

/// One table of `GET /cameras/<id>/series`: times (Unix seconds) and value columns;
/// `null` is a gap (no measurement), never zero.
class SeriesTable {
  SeriesTable.fromJson(Map<String, dynamic> json)
    : t = [for (final v in json['t'] as List<dynamic>) (v as num).toDouble()],
      columns = {
        for (final e in json.entries)
          if (e.key != 't' && e.value is List)
            e.key: [
              for (final v in e.value as List<dynamic>) (v as num?)?.toDouble(),
            ],
      };

  final List<double> t;
  final Map<String, List<double?>> columns;
}

class SeriesData {
  SeriesData.fromJson(Map<String, dynamic> json)
    : from = (json['from'] as num).toDouble(),
      to = (json['to'] as num).toDouble(),
      tz = json['tz'] as String,
      night = json['night'] as String?,
      hours = json['hours'] as int?,
      bucketSeconds = json['bucket_s'] as int? ?? 0,
      sky = SeriesTable.fromJson(json['sky'] as Map<String, dynamic>),
      status = json['status'] == null
          ? null
          : SeriesTable.fromJson(json['status'] as Map<String, dynamic>),
      ephemeris = json['ephemeris'] == null
          ? null
          : SeriesTable.fromJson(json['ephemeris'] as Map<String, dynamic>),
      hfrUsual = (json['hfr_usual'] as num?)?.toDouble();

  final double from, to;
  final String tz;
  final String? night;
  final int? hours;
  final int bucketSeconds;
  final SeriesTable sky;
  final SeriesTable? status;
  final SeriesTable? ephemeris;

  /// The camera's usual star size (px) before this night; draft E, owners only.
  final double? hfrUsual;

  double? get moonIllumination =>
      ephemeris?.columns['moon_illumination']?.firstOrNull;
}

/// An account a camera is shared with (roadmap C10).
class Member {
  Member.fromJson(Map<String, dynamic> json)
    : userId = json['user_id'] as String,
      email = json['email'] as String,
      role = json['role'] as String;

  final String userId;
  final String email;

  /// `viewer` (looks) or `admin` (also changes settings, marks detections).
  final String role;
}

/// `GET /cameras/{id}/public/profile`: the same model as the camera's local UI (SPEC §6.8).
class PublicState {
  PublicState.fromJson(Map<String, dynamic> json)
    : enabled = json['enabled'] as bool,
      url = json['url'] as String?,
      profile = json['profile'] as Map<String, dynamic>,
      onHome = json['on_home'] as bool? ?? false,
      milkyWay = json['milky_way'] as bool?;

  final bool enabled;
  final String? url;

  /// Also listed on the hub's start page (the hub's own switch, not in the profile).
  final bool onHome;

  /// The newest Milky Way picture on the page; null from a hub that does not know it.
  final bool? milkyWay;

  /// title, location_label, show_coordinates, camera, lens, computer, owner, notes and
  /// `sections` (live, loop, archive, events, sky, aurora, observatory). Sent back whole
  /// on save, so fields a newer hub adds survive.
  final Map<String, dynamic> profile;
}

/// One month or a whole year of `GET /cameras/{id}/stats` (roadmap C7).
class StatsPeriod {
  StatsPeriod.fromJson(Map<String, dynamic> json)
    : label = json['label'] as String,
      nights = json['nights'] as int,
      clearNights = json['clear_nights'] as int,
      clearHours = (json['clear_hours'] as num).toDouble(),
      bestSqm = (json['best_sqm'] as num?)?.toDouble(),
      meteors = json['meteors'] as int,
      aurora = json['aurora'] as int,
      storms = json['storms'] as int,
      estimatedNights = json['estimated_nights'] as int? ?? 0,
      estimatedClearNights = json['estimated_clear_nights'] as int? ?? 0,
      estimatedHours = (json['estimated_hours'] as num?)?.toDouble() ?? 0,
      unjudgedNights = json['unjudged_nights'] as int? ?? 0;

  final String label;

  /// Nights with any data; clear ones have at least two clear hours.
  final int nights;
  final int clearNights;
  final double clearHours;
  final double? bestSqm;
  final int meteors;
  final int aurora;
  final int storms;

  /// Nights without measurements whose clear hours the camera estimated from its
  /// timelapse (SPEC §6.7). Never part of the fields above; always shown as estimated.
  final int estimatedNights;
  final int estimatedClearNights;
  final double estimatedHours;

  /// Nights the camera could not judge: "no data".
  final int unjudgedNights;
}

class YearStats {
  YearStats.fromJson(Map<String, dynamic> json)
    : year = json['year'] as int,
      months = [
        for (final m in json['months'] as List<dynamic>)
          StatsPeriod.fromJson(m as Map<String, dynamic>),
      ],
      total = StatsPeriod.fromJson(json['total'] as Map<String, dynamic>),
      showers = {
        for (final e in (json['showers'] as Map<String, dynamic>).entries)
          e.key: e.value as int,
      },
      years = [for (final y in json['years'] as List<dynamic>) y as int],
      sqmTrendText = json['sqm_trend_text'] as String? ?? '',
      reviewYear = json['review_year'] as int?,
      sqmMonths = [
        for (final m in json['sqm_months'] as List<dynamic>? ?? const [])
          (
            label: (m as List<dynamic>)[0] as String,
            sqm: (m[1] as num).toDouble(),
          ),
      ];

  final int year;
  final List<StatsPeriod> months;
  final StatsPeriod total;

  /// Meteor showers by name, most meteors first.
  final Map<String, int> showers;

  /// Years with data, newest first.
  final List<int> years;

  /// Roadmap N5: how the sky brightness changes over the years ('' without data), and
  /// the monthly values behind it (mag/″², higher is darker).
  final String sqmTrendText;
  final List<({String label, double sqm})> sqmMonths;

  /// The year in review of this year when there is one (from 15 December), else null.
  final int? reviewYear;
}

/// A CSV export (roadmap C11), e.g. `meteors` → `meteors.csv`.
class ExportItem {
  ExportItem.fromJson(Map<String, dynamic> json)
    : name = json['name'] as String,
      title = json['title'] as String,
      filename = json['filename'] as String;

  final String name;
  final String title;
  final String filename;
}

/// `GET /cameras/{id}/discord` (roadmap H5); [webhook] without its secret part.
class DiscordState {
  DiscordState.fromJson(Map<String, dynamic> json)
    : configured = json['configured'] as bool,
      webhook = json['webhook'] as String?,
      kinds = [for (final k in json['kinds'] as List<dynamic>) k as String],
      summary = json['summary'] as bool,
      broken = json['broken'] as bool,
      available = {
        for (final e in (json['available'] as Map<String, dynamic>).entries)
          e.key: e.value as String,
      };

  final bool configured;
  final String? webhook;
  final List<String> kinds;
  final bool summary;

  /// Discord no longer knows the webhook: the owner enters a new one.
  final bool broken;

  /// Every kind that can go to the channel, with its German label.
  final Map<String, String> available;
}

/// An object for "Ziel frei?" (roadmap H4), e.g. `M31` or `jupiter`.
class TargetItem {
  TargetItem.fromJson(Map<String, dynamic> json)
    : key = json['key'] as String,
      label = json['label'] as String,
      kind = json['kind'] as String;

  final String key;
  final String label;

  /// `planet`, or the Messier type (`gx`, `gc`, `oc`, …).
  final String kind;
}

class TargetHourItem {
  TargetHourItem.fromJson(Map<String, dynamic> json)
    : at = DateTime.parse(json['at'] as String),
      alt = (json['alt'] as num).toDouble(),
      direction = json['direction'] as String,
      clouds = json['clouds'] as int?,
      moonNear = json['moon_near'] as bool,
      verdict = json['verdict'] as String,
      verdictText = json['verdict_text'] as String;

  final DateTime at;
  final double alt;
  final String direction;
  final int? clouds;
  final bool moonNear;

  /// `clear`, `partly`, `cloudy`, `low` or `bright`.
  final String verdict;
  final String verdictText;
}

class TargetPlan {
  TargetPlan.fromJson(Map<String, dynamic> json)
    : label = json['label'] as String,
      summary = json['summary'] as String,
      alt = (json['alt'] as num).toDouble(),
      direction = json['direction'] as String,
      cloudCover = (json['cloud_cover'] as num?)?.toDouble(),
      cloudSource = json['cloud_source'] as String? ?? '',
      verdict = json['verdict'] as String,
      verdictText = json['verdict_text'] as String,
      hours = [
        for (final h in json['hours'] as List<dynamic>)
          TargetHourItem.fromJson(h as Map<String, dynamic>),
      ];

  final String label;
  final String summary;
  final double alt;
  final String direction;

  /// What the camera sees now (0..1), or null without a fresh value.
  final double? cloudCover;

  /// "in Richtung des Objekts" (cloud map) or "ganzer Himmel"; empty from older hubs.
  final String cloudSource;
  final String verdict;
  final String verdictText;
  final List<TargetHourItem> hours;
}

/// A direction in the sky: altitude and azimuth in degrees.
typedef SkyDir = ({double alt, double az});

typedef SkyObject = ({
  String label,
  String kind,
  SkyDir dir,
  String? key,
  double? mag,
});

SkyDir _dir(List<dynamic> v) =>
    (alt: (v[0] as num).toDouble(), az: (v[1] as num).toDouble());

/// Roadmap N6: what lies in which direction above the camera (`GET …/sky-view`).
class SkyViewData {
  SkyViewData.fromJson(Map<String, dynamic> json)
    : lines = [
        for (final line in json['lines'] as List<dynamic>)
          [for (final p in line as List<dynamic>) _dir(p as List<dynamic>)],
      ],
      objects = [
        for (final o in json['objects'] as List<dynamic>)
          (
            label: (o as Map<String, dynamic>)['label'] as String,
            kind: o['kind'] as String,
            dir: (
              alt: (o['alt'] as num).toDouble(),
              az: (o['az'] as num).toDouble(),
            ),
            // The public sky view's catalogue (search, object info); null otherwise.
            key: o['key'] as String?,
            mag: (o['mag'] as num?)?.toDouble(),
          ),
      ],
      meteors = [
        for (final m in json['meteors'] as List<dynamic>)
          (
            at: DateTime.parse((m as Map<String, dynamic>)['at'] as String),
            start: _dir(m['start'] as List<dynamic>),
            end: _dir(m['end'] as List<dynamic>),
          ),
      ],
      // SPEC §6.4 Overflights; missing from hubs before roadmap L29.
      overflights = [
        for (final o in (json['overflights'] as List<dynamic>?) ?? const [])
          (
            at: DateTime.parse((o as Map<String, dynamic>)['at'] as String),
            start: _dir(o['start'] as List<dynamic>),
            end: _dir(o['end'] as List<dynamic>),
            kind: o['kind'] as String,
            name: o['name'] as String?,
          ),
      ];

  final List<List<SkyDir>> lines;
  final List<SkyObject> objects;
  final List<({DateTime at, SkyDir start, SkyDir end})> meteors;
  final List<
    ({DateTime at, SkyDir start, SkyDir end, String kind, String? name})
  >
  overflights;
}

/// A public camera for the app without login (hub `/api/v1/public`, app_public.py):
/// only what its public page shows.
class PublicCamera {
  PublicCamera.fromJson(Map<String, dynamic> json)
    : slug = json['slug'] as String,
      title = json['title'] as String,
      place = json['place'] as String? ?? '',
      lat = (json['lat'] as num?)?.toDouble(),
      lon = (json['lon'] as num?)?.toDouble(),
      online = json['online'] as bool? ?? false,
      imageAt = _optionalDate(json['image_at']),
      night = json['night'] as bool?;

  final String slug;
  final String title;
  final String place;

  /// Rounded to 0.1°, null when the owner does not show the place.
  final double? lat;
  final double? lon;
  final bool online;

  /// Null without a picture or when the live image is not public.
  final DateTime? imageAt;
  final bool? night;
}

/// A detection on a public page; [url] is a path on the hub (`/sky/…`).
class PublicEvent {
  PublicEvent.fromJson(Map<String, dynamic> json)
    : slug = json['slug'] as String,
      camera = json['camera'] as String,
      kind = json['kind'] as String,
      title = json['title'] as String,
      at = DateTime.parse(json['at'] as String),
      nightId = json['night_id'] as String,
      url = json['url'] as String;

  final String slug;
  final String camera;
  final String kind;
  final String title;
  final DateTime at;
  final String nightId;
  final String url;
}

class PublicMilkyWay {
  PublicMilkyWay.fromJson(Map<String, dynamic> json)
    : nightId = json['night_id'] as String,
      url = json['url'] as String,
      frames = json['frames'] as int?,
      sights = NightSights.fromJson(json['sights'] as Map<String, dynamic>);

  final String nightId;
  final String url;
  final int? frames;
  final NightSights sights;
}

class PublicCameraDetail extends PublicCamera {
  PublicCameraDetail.fromJson(super.json)
    : locationLabel = json['location_label'] as String? ?? '',
      camera = json['camera'] as String? ?? '',
      lens = json['lens'] as String? ?? '',
      computer = json['computer'] as String? ?? '',
      owner = json['owner'] as String? ?? '',
      notes = json['notes'] as String? ?? '',
      facts = (json['facts'] as Map<String, dynamic>?) ?? const {},
      liveUrl = json['live_url'] as String?,
      pageUrl = json['page_url'] as String? ?? '/sky/${json['slug']}',
      loop = [
        for (final f in (json['loop'] as List<dynamic>? ?? const []))
          (f as Map<String, dynamic>)['url'] as String,
      ],
      lastNight = json['last_night'] as String?,
      products = {
        for (final p in (json['products'] as List<dynamic>? ?? const []))
          (p as Map<String, dynamic>)['name'] as String: p['url'] as String,
      },
      videoUrl = json['video_url'] as String?,
      milkyWay = json['milky_way'] == null
          ? null
          : PublicMilkyWay.fromJson(json['milky_way'] as Map<String, dynamic>),
      events = [
        for (final e in (json['events'] as List<dynamic>? ?? const []))
          PublicEvent.fromJson(e as Map<String, dynamic>),
      ],
      super.fromJson();

  final String locationLabel;
  final String camera;
  final String lens;
  final String computer;
  final String owner;
  final String notes;

  /// The latest picture's facts: mode, sun_elevation, exposure_s, gain, cloud_cover
  /// (0..1), sqm_mag, stars; each may be missing.
  final Map<String, dynamic> facts;
  final String? liveUrl;
  final String pageUrl;

  /// Thumbnails of the last hour, oldest first.
  final List<String> loop;
  final String? lastNight;

  /// `keogram.jpg`, `startrails.jpg` → thumbnail path (`?full=1` for the full image).
  final Map<String, String> products;
  final String? videoUrl;

  /// The newest Milky Way picture, when the owner shows it.
  final PublicMilkyWay? milkyWay;
  final List<PublicEvent> events;
}

extension PublicSky on HubClient {
  Future<List<PublicCamera>> publicCameras() async => [
    for (final c in await _send('GET', '/public/cameras') as List<dynamic>)
      PublicCamera.fromJson(c as Map<String, dynamic>),
  ];

  Future<PublicCameraDetail> publicCamera(String slug) async =>
      PublicCameraDetail.fromJson(
        await _send('GET', '/public/cameras/$slug') as Map<String, dynamic>,
      );

  /// "Gerade passiert": the newest detections of all listed public cameras.
  Future<List<PublicEvent>> publicFeed() async {
    final json = await _send('GET', '/public/feed') as Map<String, dynamic>;
    return [
      for (final e in json['events'] as List<dynamic>)
        PublicEvent.fromJson(e as Map<String, dynamic>),
    ];
  }

  /// A path on the hub's website (`/sky/…`, `/start`) as a full URL.
  Uri site(String path) => Uri.parse(baseUrl).resolve(path);
}

/// One hour of a night on "Himmel" (hub `/api/v1/public/sky`, app_sky.py).
class SkyHour {
  SkyHour.fromJson(Map<String, dynamic> json)
    : at = DateTime.parse(json['at'] as String),
      clouds = json['clouds'] as int?,
      low = json['low'] as int?,
      mid = json['mid'] as int?,
      high = json['high'] as int?,
      rain = json['rain'] as int?,
      windKmh = (json['wind_kmh'] as num?)?.toDouble(),
      moonUp = json['moon_up'] as bool? ?? false,
      good = json['good'] as bool? ?? false;

  final DateTime at;
  final int? clouds;
  final int? low;
  final int? mid;
  final int? high;
  final int? rain;
  final double? windKmh;
  final bool moonUp;
  final bool good;
}

class SkyNight {
  SkyNight.fromJson(Map<String, dynamic> json)
    : evening = DateTime.parse(json['evening'] as String),
      verdict = json['verdict'] as String,
      summary = json['summary'] as String? ?? '',
      sunset = _optionalDate(json['sunset']),
      dusk = _optionalDate(json['dusk']),
      dawn = _optionalDate(json['dawn']),
      sunrise = _optionalDate(json['sunrise']),
      moonrise = _optionalDate(json['moonrise']),
      moonset = _optionalDate(json['moonset']),
      moonIllumination = (json['moon_illumination'] as num?)?.toDouble() ?? 0,
      moonPhase = json['moon_phase'] as String? ?? '',
      bestStart = _optionalDate(json['best_start']),
      bestEnd = _optionalDate(json['best_end']),
      goodHours = json['good_hours'] as int? ?? 0,
      hours = [
        for (final h in json['hours'] as List<dynamic>? ?? const [])
          SkyHour.fromJson(h as Map<String, dynamic>),
      ];

  /// The local date of the evening.
  final DateTime evening;

  /// `good`, `fair`, `cloudy`, `unknown` (no forecast) or `bright` (never dark).
  final String verdict;
  final String summary;
  final DateTime? sunset;
  final DateTime? dusk;
  final DateTime? dawn;
  final DateTime? sunrise;
  final DateTime? moonrise;
  final DateTime? moonset;
  final double moonIllumination;
  final String moonPhase;
  final DateTime? bestStart;
  final DateTime? bestEnd;
  final int goodHours;
  final List<SkyHour> hours;

  int? get maxClouds {
    final c = [for (final h in hours) ?h.clouds];
    return c.isEmpty ? null : c.reduce((a, b) => a > b ? a : b);
  }
}

class SkyPass {
  SkyPass.fromJson(Map<String, dynamic> json)
    : name = json['name'] as String,
      start = DateTime.parse(json['start'] as String),
      end = DateTime.parse(json['end'] as String),
      maxAltitude = (json['max_altitude'] as num).toDouble(),
      startAzimuth = (json['start_azimuth'] as num).toDouble(),
      endAzimuth = (json['end_azimuth'] as num).toDouble();

  final String name;
  final DateTime start;
  final DateTime end;
  final double maxAltitude;
  final double startAzimuth;
  final double endAzimuth;
}

class SkyForecast {
  SkyForecast.fromJson(Map<String, dynamic> json)
    : lat = (json['lat'] as num).toDouble(),
      lon = (json['lon'] as num).toDouble(),
      nights = [
        for (final n in json['nights'] as List<dynamic>)
          SkyNight.fromJson(n as Map<String, dynamic>),
      ],
      kpNow = ((json['aurora'] as Map<String, dynamic>?)?['now'] as num?)
          ?.toDouble(),
      kpDays = [
        for (final d
            in ((json['aurora'] as Map<String, dynamic>?)?['days']
                    as List<dynamic>? ??
                const []))
          (
            day: DateTime.parse((d as Map<String, dynamic>)['day'] as String),
            kp: (d['kp'] as num).toDouble(),
          ),
      ],
      kpNeeded = ((json['aurora'] as Map<String, dynamic>?)?['needed'] as num?)
          ?.toDouble(),
      passes = [
        for (final p in json['passes'] as List<dynamic>? ?? const [])
          SkyPass.fromJson(p as Map<String, dynamic>),
      ],
      nearby = json['nearby'] as Map<String, dynamic>?,
      planets = [
        for (final p in json['planets'] as List<dynamic>? ?? const [])
          SkyPlanet.fromJson(p as Map<String, dynamic>),
      ];

  final double lat;
  final double lon;
  final List<SkyNight> nights;
  final double? kpNow;
  final List<({DateTime day, double kp})> kpDays;

  /// From this Kp on, aurora can show low in the poleward sky at this place.
  final double? kpNeeded;
  final List<SkyPass> passes;

  /// The nearest public camera's sky now: slug, title, distance_km, at, cloud_cover,
  /// sqm_mag; null without one within 60 km.
  final Map<String, dynamic>? nearby;

  /// Naked-eye planets tonight (empty from older hubs).
  final List<SkyPlanet> planets;
}

class SkyPlanet {
  SkyPlanet.fromJson(Map<String, dynamic> json)
    : key = json['key'] as String,
      name = json['name'] as String,
      start = DateTime.parse(json['start'] as String),
      end = DateTime.parse(json['end'] as String),
      best = DateTime.parse(json['best'] as String),
      altitude = (json['altitude'] as num).toDouble(),
      azimuth = (json['azimuth'] as num).toDouble();

  final String key;
  final String name;
  final DateTime start;
  final DateTime end;
  final DateTime best;
  final double altitude;
  final double azimuth;
}

class CalendarItem {
  CalendarItem.fromJson(Map<String, dynamic> json)
    : kind = json['kind'] as String,
      at = DateTime.parse(json['at'] as String),
      allDay = json['all_day'] as bool? ?? false,
      title = json['title'] as String,
      text = json['text'] as String? ?? '';

  /// `shower`, `new_moon`, `full_moon`, `aurora`, `pass`, `good_night`, `moon_planet`,
  /// `lunar_eclipse`, `solar_eclipse`.
  final String kind;
  final DateTime at;
  final bool allDay;
  final String title;
  final String text;
}

/// A place from the hub's search (`/karte/suche`, Nominatim through the hub).
class Place {
  const Place(this.name, this.lat, this.lon);

  factory Place.fromJson(Map<String, dynamic> json) => Place(
    json['name'] as String,
    (json['lat'] as num).toDouble(),
    (json['lon'] as num).toDouble(),
  );

  final String name;
  final double lat;
  final double lon;

  Map<String, Object> toJson() => {'name': name, 'lat': lat, 'lon': lon};
}

extension PublicSkyForecast on HubClient {
  /// The place goes out rounded to 0.1° (about 10 km).
  Map<String, String> _place(double lat, double lon, String? tz) => {
    'lat': lat.toStringAsFixed(1),
    'lon': lon.toStringAsFixed(1),
    'tz': ?tz,
  };

  Future<SkyForecast> publicSky(double lat, double lon, {String? tz}) async =>
      SkyForecast.fromJson(
        await _sendUri('GET', _uri('/public/sky', _place(lat, lon, tz)))
            as Map<String, dynamic>,
      );

  Future<List<CalendarItem>> publicCalendar(
    double lat,
    double lon, {
    String? tz,
  }) async {
    final json =
        await _sendUri('GET', _uri('/public/calendar', _place(lat, lon, tz)))
            as Map<String, dynamic>;
    return [
      for (final i in json['items'] as List<dynamic>)
        CalendarItem.fromJson(i as Map<String, dynamic>),
    ];
  }

  Future<List<Place>> searchPlaces(String query) async {
    final json = await _sendUri(
      'GET',
      Uri.parse(
        baseUrl,
      ).replace(path: '/karte/suche', queryParameters: {'q': query}),
    );
    return [
      for (final p in json as List<dynamic>)
        Place.fromJson(p as Map<String, dynamic>),
    ];
  }
}

/// Our explanation of a sky object, with a freely licensed photo where there is one
/// (hub `/api/v1/public/sky-objects/{key}`).
class SkyObjectInfo {
  SkyObjectInfo.fromJson(Map<String, dynamic> json)
    : key = json['key'] as String,
      kind = json['kind'] as String,
      kindLabel = json['kind_label'] as String,
      text = json['text'] as String,
      photo = json['photo'] as Map<String, dynamic>?;

  final String key;
  final String kind;
  final String kindLabel;
  final String text;

  /// url (on the hub), author, licence, licence_url, page (on Wikimedia Commons).
  final Map<String, dynamic>? photo;
}

extension PublicSkyView on HubClient {
  /// The sky view at a place, for everyone; the place goes out rounded to 0.1°.
  Future<SkyViewData> publicSkyView(double lat, double lon) async =>
      SkyViewData.fromJson(
        await _sendUri(
              'GET',
              _uri('/public/sky-view', {
                'lat': lat.toStringAsFixed(1),
                'lon': lon.toStringAsFixed(1),
              }),
            )
            as Map<String, dynamic>,
      );

  Future<SkyObjectInfo> skyObject(String key) async => SkyObjectInfo.fromJson(
    await _send('GET', '/public/sky-objects/$key') as Map<String, dynamic>,
  );
}

/// What to compare the sky with (hub `/api/v1/reports/chart`): a constellation as it
/// stands now, its stars as (x, y, mag) in degrees, y toward the zenith.
class ReportChart {
  ReportChart.fromJson(Map<String, dynamic> json)
    : ready = json['ready'] as bool,
      reason = json['reason'] as String?,
      key = json['key'] as String?,
      name = json['name'] as String?,
      altitude = (json['altitude'] as num?)?.toDouble(),
      azimuth = (json['azimuth'] as num?)?.toDouble(),
      stars = [
        for (final s in json['stars'] as List<dynamic>? ?? const [])
          (
            x: ((s as List<dynamic>)[0] as num).toDouble(),
            y: (s[1] as num).toDouble(),
            mag: (s[2] as num).toDouble(),
          ),
      ],
      limits = [
        for (final l in json['limits'] as List<dynamic>? ?? const [])
          (l as num).toDouble(),
      ],
      sunAltitude = (json['sun_altitude'] as num).toDouble(),
      moonUp = json['moon_up'] as bool? ?? false,
      moonIllumination = (json['moon_illumination'] as num?)?.toDouble() ?? 0,
      nextAt = _optionalDate(json['next_at']);

  final bool ready;
  final String? reason;
  final String? key;
  final String? name;
  final double? altitude;
  final double? azimuth;
  final List<({double x, double y, double mag})> stars;
  final List<double> limits;
  final double sunAltitude;
  final bool moonUp;
  final double moonIllumination;

  /// The next report is possible from then (once an hour).
  final DateTime? nextAt;
}

extension SkyReports on HubClient {
  Map<String, String> _at(double lat, double lon) => {
    'lat': lat.toStringAsFixed(1),
    'lon': lon.toStringAsFixed(1),
  };

  Future<ReportChart> reportChart(double lat, double lon) async =>
      ReportChart.fromJson(
        await _sendUri('GET', _uri('/reports/chart', _at(lat, lon)))
            as Map<String, dynamic>,
      );

  /// Returns sqm, label, limit_mag, next_at.
  Future<Map<String, dynamic>> sendReport({
    required double lat,
    required double lon,
    required String constellation,
    required double limit,
    required bool clouds,
  }) async =>
      await _send(
            'POST',
            '/reports',
            body: {
              'lat': double.parse(lat.toStringAsFixed(1)),
              'lon': double.parse(lon.toStringAsFixed(1)),
              'constellation': constellation,
              'limit_mag': limit,
              'clouds': clouds,
            },
          )
          as Map<String, dynamic>;

  /// count, last_sqm, last_at, next_at.
  Future<Map<String, dynamic>> myReports() async =>
      await _send('GET', '/reports/mine') as Map<String, dynamic>;
}

/// An aurora report as the hub lists it (`/api/v1/sightings/aurora`).
class AuroraSighting {
  AuroraSighting.fromJson(Map<String, dynamic> json)
    : id = json['id'] as String,
      at = DateTime.parse(json['at'] as String),
      distanceKm = (json['distance_km'] as num).toDouble(),
      nakedEye = json['naked_eye'] as bool,
      details = [for (final d in json['details'] as List<dynamic>) d as String],
      photo = json['photo'] as String?,
      thumb = json['thumb'] as String?,
      author = json['author'] as String?,
      photoState = json['photo_state'] as String?;

  final String id;
  final DateTime at;
  final double distanceKm;
  final bool nakedEye;
  final List<String> details;

  /// Paths on the hub, only once an admin approved the photo.
  final String? photo;
  final String? thumb;
  final String? author;

  /// Your own report's photo: pending, approved, rejected or none.
  final String? photoState;
}

extension Sightings on HubClient {
  /// Returns cameras [{at, title, image}], tracks [path], others_km [km], id.
  Future<Map<String, dynamic>> reportFireball({
    required DateTime seenAt,
    required double lat,
    required double lon,
    SkyDir? start,
    SkyDir? end,
    required String brightness,
    required List<String> details,
  }) async =>
      await _send(
            'POST',
            '/sightings/fireball',
            body: {
              'seen_at': seenAt.toUtc().toIso8601String(),
              'lat': double.parse(lat.toStringAsFixed(1)),
              'lon': double.parse(lon.toStringAsFixed(1)),
              if (start != null) 'start': [start.alt, start.az],
              if (end != null) 'end': [end.alt, end.az],
              'brightness': brightness,
              'details': details,
            },
          )
          as Map<String, dynamic>;

  Future<AuroraSighting> reportAurora({
    required double lat,
    required double lon,
    required bool nakedEye,
    required List<String> details,
    Uint8List? photo,
    String photoName = 'photo.jpg',
    String author = '',
  }) async {
    final request = http.MultipartRequest('POST', _uri('/sightings/aurora'))
      ..fields.addAll({
        'lat': lat.toStringAsFixed(1),
        'lon': lon.toStringAsFixed(1),
        'naked_eye': '$nakedEye',
        'details': details.join(','),
        'author': author,
        'licence': '${photo != null}',
      });
    if (photo != null) {
      request.files.add(
        http.MultipartFile.fromBytes('photo', photo, filename: photoName),
      );
    }
    return AuroraSighting.fromJson(
      await _sendMultipart(request) as Map<String, dynamic>,
    );
  }

  Future<List<AuroraSighting>> auroraNearby(double lat, double lon) async => [
    for (final a
        in await _sendUri(
              'GET',
              _uri('/sightings/aurora', {
                'lat': lat.toStringAsFixed(1),
                'lon': lon.toStringAsFixed(1),
              }),
            )
            as List<dynamic>)
      AuroraSighting.fromJson(a as Map<String, dynamic>),
  ];

  Future<void> flagAurora(String id) =>
      _send('POST', '/sightings/aurora/$id/flag');

  // Roadmap N12: notification rules of one's own.
  static const _rules = '/account/rules';

  Future<NotifyRules> notifyRules() async =>
      NotifyRules.fromJson(await _send('GET', _rules) as Map<String, dynamic>);

  /// Adds a rule, or changes the one with [id]; [rule] is the whole rule.
  Future<void> saveNotifyRule(Map<String, Object?> rule, {String? id}) => _send(
    id == null ? 'POST' : 'PUT',
    id == null ? _rules : '$_rules/$id',
    body: rule,
  );

  Future<void> switchNotifyRule(String id, bool on) =>
      _send('PUT', '$_rules/$id/enabled', body: {'enabled': on});

  Future<void> deleteNotifyRule(String id) => _send('DELETE', '$_rules/$id');

  /// Sends a test message; the returned rule says what went wrong, if anything.
  Future<NotifyRule> testNotifyRule(String id) async => NotifyRule.fromJson(
    await _send('POST', '$_rules/$id/test') as Map<String, dynamic>,
  );

  Future<RulePreview> previewNotifyRule(String camera, RuleSpec spec) async =>
      RulePreview.fromJson(
        await _send(
              'POST',
              '$_rules/preview',
              body: {'camera': camera, 'spec': spec.toJson()},
            )
            as Map<String, dynamic>,
      );

  Future<Map<String, dynamic>> alerts() async =>
      await _send('GET', '/account/alerts') as Map<String, dynamic>;

  Future<Map<String, dynamic>> updateAlerts(
    Map<String, Object?> changes,
  ) async =>
      await _send('PUT', '/account/alerts', body: changes)
          as Map<String, dynamic>;
}

/// The hub's Firebase identifiers for the app (public; `GET /api/v1/push/config`).
class PushConfig {
  PushConfig.fromJson(Map<String, dynamic> json)
    : projectId = json['project_id'] as String,
      senderId = json['sender_id'] as String,
      androidAppId = json['android_app_id'] as String? ?? '',
      androidApiKey = json['android_api_key'] as String? ?? '',
      iosAppId = json['ios_app_id'] as String? ?? '',
      iosApiKey = json['ios_api_key'] as String? ?? '';

  final String projectId;
  final String senderId;
  final String androidAppId;
  final String androidApiKey;
  final String iosAppId;
  final String iosApiKey;
}

extension Push on HubClient {
  /// Null while the hub has no push (404).
  Future<PushConfig?> pushConfig() async {
    try {
      return PushConfig.fromJson(
        await _send('GET', '/push/config') as Map<String, dynamic>,
      );
    } on HubException catch (e) {
      if (e.statusCode == 404) return null;
      rethrow;
    }
  }

  Future<void> registerPushToken(String token, String platform) => _send(
    'POST',
    '/push/tokens',
    body: {'token': token, 'platform': platform},
  );

  Future<void> unregisterPushToken(String token, String platform) => _send(
    'POST',
    '/push/tokens/delete',
    body: {'token': token, 'platform': platform},
  );
}

/// A SharedSky station (SPEC §10): a camera with other software in the network.
class Station {
  Station({
    required this.id,
    required this.name,
    required this.software,
    required this.state,
    this.reason,
    this.url,
    this.lastSeenAt,
    this.hasImage = false,
    this.oriented = false,
    this.clockTrusted = false,
    this.framesToday = 0,
    this.meteorsToday = 0,
    this.visibility,
    this.publicUrl,
    this.publicFrom,
    this.publicWaiting = false,
  });

  factory Station.fromJson(Map<String, dynamic> json) => Station(
    id: json['id'] as String,
    name: json['name'] as String,
    software: json['software'] as String,
    state: json['state'] as String,
    reason: json['reason'] as String?,
    url: json['url'] as String?,
    lastSeenAt: json['last_seen_at'] == null
        ? null
        : DateTime.parse(json['last_seen_at'] as String),
    hasImage: json['has_image'] as bool? ?? false,
    oriented: json['oriented'] as bool? ?? false,
    clockTrusted: json['clock_trusted'] as bool? ?? false,
    framesToday: json['frames_today'] as int? ?? 0,
    meteorsToday: json['meteors_today'] as int? ?? 0,
    visibility: json['visibility'] == null
        ? null
        : StationVisibility.fromJson(
            json['visibility'] as Map<String, dynamic>,
          ),
    publicUrl: json['public_url'] as String?,
    publicFrom: json['public_from'] == null
        ? null
        : DateTime.parse(json['public_from'] as String),
    publicWaiting: json['public_waiting'] as bool? ?? false,
  );

  final String id;
  final String name;

  /// `allsky` (its SharedSky module), `indi-allsky`, `image-url` (cameras by their image
  /// address, Allsky without the module too), `zenivo` or `other`.
  final String software;

  /// connected, waiting (nothing received yet), pending, declined or paused.
  final String state;
  final String? reason;
  final String? url;
  final DateTime? lastSeenAt;
  final bool hasImage;
  final bool oriented;
  final bool clockTrusted;
  final int framesToday;
  final int meteorsToday;

  /// What the station shows publicly (SPEC §10.6); null from a hub before these choices.
  final StationVisibility? visibility;
  final String? publicUrl;

  /// A station that joined before the choices: they hold from then on; while its owner's
  /// mail has not gone out, [publicWaiting] without a date.
  final DateTime? publicFrom;
  final bool publicWaiting;
}

/// SPEC §10.6 Visibility: the owner's four choices; the defaults are the hub's.
class StationVisibility {
  const StationVisibility({
    this.named = true,
    this.onMap = true,
    this.page = true,
    this.images = false,
  });

  factory StationVisibility.fromJson(Map<String, dynamic> json) =>
      StationVisibility(
        named: json['named'] as bool? ?? true,
        onMap: json['on_map'] as bool? ?? true,
        page: json['page'] as bool? ?? true,
        images: json['images'] as bool? ?? false,
      );

  final bool named;
  final bool onMap;
  final bool page;
  final bool images;

  StationVisibility copyWith({
    bool? named,
    bool? onMap,
    bool? page,
    bool? images,
  }) => StationVisibility(
    named: named ?? this.named,
    onMap: onMap ?? this.onMap,
    page: page ?? this.page,
    images: images ?? this.images,
  );

  Map<String, Object> toJson() => {
    'named': named,
    'on_map': onMap,
    'page': page,
    'images': images,
  };
}

/// The answer to "Kamera verbinden": the secret only this once.
class StationCreated {
  StationCreated({
    required this.station,
    required this.docsUrl,
    this.secret,
    this.baseUrl,
  });

  factory StationCreated.fromJson(Map<String, dynamic> json) => StationCreated(
    station: Station.fromJson(json['station'] as Map<String, dynamic>),
    secret: json['secret'] as String?,
    baseUrl: json['base_url'] as String?,
    docsUrl: json['docs_url'] as String,
  );

  final Station station;
  final String? secret;

  /// indi-allsky's "Base URL" (SyncAPI).
  final String? baseUrl;
  final String docsUrl;
}

/// What the app needs to know before sign-in (`/public/hub`).
class HubInfo {
  HubInfo({required this.openSignup, required this.signupUrl});

  factory HubInfo.fromJson(Map<String, dynamic> json) => HubInfo(
    openSignup: json['open_signup'] as bool? ?? false,
    signupUrl: Uri.parse(json['signup_url'] as String),
  );

  /// Anyone may create an account on the web (behind Turnstile).
  final bool openSignup;

  /// The sign-up, or asking for access while it is closed.
  final Uri signupUrl;
}

extension Stations on HubClient {
  /// The account's stations; none from a hub without SharedSky (404).
  Future<List<Station>> stations() async {
    try {
      return [
        for (final s in await _send('GET', '/stations') as List<dynamic>)
          Station.fromJson(s as Map<String, dynamic>),
      ];
    } on HubException catch (e) {
      if (e.statusCode == 404) return [];
      rethrow;
    }
  }

  Future<Station> station(String id) async => Station.fromJson(
    await _send('GET', '/stations/$id') as Map<String, dynamic>,
  );

  /// SPEC §10.1 and §10.7, like "Kamera verbinden" on the web; a [HubException] with the
  /// hub's sentence when something is missing.
  Future<StationCreated> createStation({
    required String software,
    required String name,
    required bool terms,
    String url = '',
    double? latitude,
    double? longitude,
    double? elevationM,
    String timezone = '',
    String focalMm = '',
    String proofText = '',
    Uint8List? proof,
    String proofName = 'proof.jpg',
    StationVisibility visibility = const StationVisibility(),
  }) async {
    final request = http.MultipartRequest('POST', _uri('/stations'))
      ..fields.addAll({
        'software': software,
        'name': name,
        'terms': '$terms',
        for (final e in visibility.toJson().entries) e.key: '${e.value}',
        if (software == 'image-url') ...{
          'url': url,
          'latitude': latitude?.toString() ?? '',
          'longitude': longitude?.toString() ?? '',
          'elevation_m': elevationM?.toStringAsFixed(0) ?? '',
          'timezone': timezone,
          'focal_mm': focalMm,
          'proof_text': proofText,
        },
      });
    if (proof != null && software == 'image-url') {
      request.files.add(
        http.MultipartFile.fromBytes('proof', proof, filename: proofName),
      );
    }
    return StationCreated.fromJson(
      await _sendMultipart(request) as Map<String, dynamic>,
    );
  }

  /// SPEC §10.6: switching the page off ends its address.
  Future<Station> setStationVisibility(
    String id,
    StationVisibility visibility,
  ) async => Station.fromJson(
    await _send('PUT', '/stations/$id/visibility', body: visibility.toJson())
        as Map<String, dynamic>,
  );

  /// "Im Netz" and "Dein Himmel im Vergleich" of the account's own camera or station;
  /// null from an older hub (404).
  Future<NetworkPart?> networkPart(String deviceId) async {
    try {
      return NetworkPart.fromJson(
        await _send('GET', '/devices/$deviceId/network')
            as Map<String, dynamic>,
      );
    } on HubException catch (e) {
      if (e.statusCode == 404) return null;
      rethrow;
    }
  }

  /// The network as on /netz, without login; null from an older hub (404).
  Future<NetworkView?> networkView() async {
    try {
      return NetworkView.fromJson(
        await _send('GET', '/public/network') as Map<String, dynamic>,
      );
    } on HubException catch (e) {
      if (e.statusCode == 404) return null;
      rethrow;
    }
  }

  Future<String> renewStationSecret(String id, String password) async {
    final json = await _send(
      'POST',
      '/stations/$id/secret',
      body: {'password': password},
    );
    return (json as Map<String, dynamic>)['secret'] as String;
  }

  Future<void> deleteStation(String id, String password) =>
      _send('POST', '/stations/$id/delete', body: {'password': password});

  Uri stationImageUrl(String id, {int? bust}) =>
      _uri('/stations/$id/image.jpg', {if (bust != null) 't': '$bust'});

  // Fireballs sent later (SPEC §10.8), for a station or a camera of one's own.

  Future<LateFireballs> lateFireballs(String deviceId) async =>
      LateFireballs.fromJson(
        await _send('GET', '/devices/$deviceId/late') as Map<String, dynamic>,
      );

  /// [taken] is the mid-exposure as a wall clock in [zone] (an IANA name).
  Future<LateFireball> sendLateFireball(
    String deviceId, {
    required List<int> image,
    required String imageName,
    required DateTime taken,
    required String zone,
    required double exposureS,
  }) async {
    final request =
        http.MultipartRequest('POST', _uri('/devices/$deviceId/late'))
          ..fields.addAll({
            'taken': wallClock(taken),
            'zone': zone,
            'exposure_s': '$exposureS',
          })
          ..files.add(
            http.MultipartFile.fromBytes('image', image, filename: imageName),
          );
    return LateFireball.fromJson(
      await _sendMultipart(request) as Map<String, dynamic>,
    );
  }

  Future<LateFireball> lateFireball(String deviceId, String id) async =>
      LateFireball.fromJson(
        await _send('GET', '/devices/$deviceId/late/$id')
            as Map<String, dynamic>,
      );

  Uri lateImageUrl(String deviceId, String id) =>
      _uri('/devices/$deviceId/late/$id/image.jpg');

  Future<LateFireball> setLateTrack(
    String deviceId,
    String id,
    List<List<double>> track,
  ) async => LateFireball.fromJson(
    await _send(
          'POST',
          '/devices/$deviceId/late/$id/track',
          body: {'track': track},
        )
        as Map<String, dynamic>,
  );

  Future<LateFireball> setLateTime(
    String deviceId,
    String id, {
    required DateTime taken,
    required String zone,
    required double exposureS,
  }) async => LateFireball.fromJson(
    await _send(
          'POST',
          '/devices/$deviceId/late/$id/time',
          body: {
            'taken': wallClock(taken),
            'zone': zone,
            'exposure_s': exposureS,
          },
        )
        as Map<String, dynamic>,
  );

  Future<void> deleteLateFireball(String deviceId, String id) =>
      _send('DELETE', '/devices/$deviceId/late/$id');

  /// Null from an older hub (404) or offline: the app then asks for access as before.
  Future<HubInfo?> hubInfo() async {
    try {
      return HubInfo.fromJson(
        await _send('GET', '/public/hub') as Map<String, dynamic>,
      );
    } on Object {
      return null;
    }
  }
}

/// A fireball the network measured together (SPEC §10.6); [cameras] as results name them.
class NetworkFireball {
  NetworkFireball({
    required this.id,
    required this.at,
    required this.highKm,
    required this.lowKm,
    required this.cameras,
  });

  factory NetworkFireball.fromJson(Map<String, dynamic> json) =>
      NetworkFireball(
        id: json['id'] as String,
        at: DateTime.parse(json['at'] as String),
        highKm: (json['high_km'] as num).toDouble(),
        lowKm: (json['low_km'] as num).toDouble(),
        cameras: [
          for (final c in json['cameras'] as List<dynamic>) c as String,
        ],
      );

  final String id;
  final DateTime at;
  final double highKm;
  final double lowKm;
  final List<String> cameras;
}

/// One night of "Himmel im Vergleich": the camera's darkest reading of a clear night and
/// the range of its neighbours, mag/arcsec²; null where there is none.
class ComparedNight {
  ComparedNight({required this.nightId, this.own, this.low, this.high});

  factory ComparedNight.fromJson(Map<String, dynamic> json) => ComparedNight(
    nightId: json['night_id'] as String,
    own: (json['own'] as num?)?.toDouble(),
    low: (json['low'] as num?)?.toDouble(),
    high: (json['high'] as num?)?.toDouble(),
  );

  final String nightId;
  final double? own;
  final double? low;
  final double? high;
}

class SkyComparison {
  SkyComparison({
    required this.nights,
    required this.neighbours,
    this.difference,
  });

  factory SkyComparison.fromJson(Map<String, dynamic> json) => SkyComparison(
    nights: [
      for (final n in json['nights'] as List<dynamic>)
        ComparedNight.fromJson(n as Map<String, dynamic>),
    ],
    neighbours: json['neighbours'] as int,
    difference: (json['difference'] as num?)?.toDouble(),
  );

  final List<ComparedNight> nights;
  final int neighbours;

  /// The camera minus the neighbours' median, averaged; positive: darker.
  final double? difference;
}

/// "Im Netz": what the account's camera or station adds to the network.
class NetworkPart {
  NetworkPart({
    required this.fireballs,
    required this.meteors,
    required this.recent,
    this.since,
    this.comparison,
  });

  factory NetworkPart.fromJson(Map<String, dynamic> json) => NetworkPart(
    since: json['since'] == null
        ? null
        : DateTime.parse(json['since'] as String),
    fireballs: json['fireballs'] as int,
    meteors: json['meteors'] as int,
    recent: [
      for (final f in json['recent'] as List<dynamic>)
        NetworkFireball.fromJson(f as Map<String, dynamic>),
    ],
    comparison: json['comparison'] == null
        ? null
        : SkyComparison.fromJson(json['comparison'] as Map<String, dynamic>),
  );

  final DateTime? since;
  final int fireballs;
  final int meteors;
  final List<NetworkFireball> recent;
  final SkyComparison? comparison;
}

/// Someone taking part, as /netz lists them; [slug] opens their public page.
class NetworkMember {
  NetworkMember({
    required this.name,
    required this.kind,
    required this.active,
    required this.meteors,
    required this.fireballs,
    this.slug,
    this.software,
    this.since,
  });

  factory NetworkMember.fromJson(Map<String, dynamic> json) => NetworkMember(
    name: json['name'] as String,
    slug: json['slug'] as String?,
    kind: json['kind'] as String,
    software: json['software'] as String?,
    since: json['since'] == null
        ? null
        : DateTime.parse(json['since'] as String),
    active: json['active'] as bool,
    meteors: json['meteors'] as int,
    fireballs: json['fireballs'] as int,
  );

  final String name;
  final String? slug;

  /// `camera` (allskyhub) or `station` (SharedSky).
  final String kind;
  final String? software;
  final DateTime? since;
  final bool active;
  final int meteors;
  final int fireballs;
}

class NetworkPoint {
  NetworkPoint({
    required this.lat,
    required this.lon,
    required this.title,
    required this.kind,
    required this.active,
    this.slug,
  });

  factory NetworkPoint.fromJson(Map<String, dynamic> json) => NetworkPoint(
    lat: (json['lat'] as num).toDouble(),
    lon: (json['lon'] as num).toDouble(),
    title: json['title'] as String,
    slug: json['slug'] as String?,
    kind: json['kind'] as String,
    active: json['active'] as bool,
  );

  final double lat;
  final double lon;
  final String title;
  final String? slug;
  final String kind;
  final bool active;
}

/// The network as on /netz (SPEC §10.6).
class NetworkView {
  NetworkView({
    required this.cameras,
    required this.stations,
    required this.active,
    required this.meteorsTonight,
    required this.fireballsMonth,
    required this.showersTonight,
    required this.tonight,
    required this.darkest,
    required this.members,
    required this.points,
  });

  factory NetworkView.fromJson(Map<String, dynamic> json) => NetworkView(
    cameras: json['cameras'] as int,
    stations: json['stations'] as int,
    active: json['active'] as int,
    meteorsTonight: json['meteors_tonight'] as int,
    fireballsMonth: json['fireballs_month'] as int,
    showersTonight: [
      for (final s in json['showers_tonight'] as List<dynamic>)
        (
          name: (s as Map<String, dynamic>)['name'] as String,
          count: s['count'] as int,
        ),
    ],
    tonight: [
      for (final f in json['tonight'] as List<dynamic>)
        NetworkFireball.fromJson(f as Map<String, dynamic>),
    ],
    darkest: [
      for (final r in json['darkest'] as List<dynamic>)
        (
          name: (r as Map<String, dynamic>)['name'] as String,
          slug: r['slug'] as String?,
          kind: r['kind'] as String,
          sqm: (r['sqm'] as num).toDouble(),
        ),
    ],
    members: [
      for (final m in json['members'] as List<dynamic>)
        NetworkMember.fromJson(m as Map<String, dynamic>),
    ],
    points: [
      for (final p in json['points'] as List<dynamic>)
        NetworkPoint.fromJson(p as Map<String, dynamic>),
    ],
  );

  final int cameras;
  final int stations;
  final int active;
  final int meteorsTonight;
  final int fireballsMonth;
  final List<({String name, int count})> showersTonight;
  final List<NetworkFireball> tonight;
  final List<({String name, String? slug, String kind, double sqm})> darkest;
  final List<NetworkMember> members;
  final List<NetworkPoint> points;
}

/// A mark over the picture (star, planet, satellite, aircraft), in frame pixels.
class SkyMark {
  const SkyMark(this.x, this.y, this.text, [this.trail = const []]);

  factory SkyMark.fromJson(Map<String, dynamic> json) => SkyMark(
    (json['x'] as num).toDouble(),
    (json['y'] as num).toDouble(),
    json['text'] as String? ?? '',
    parseSvgPath(json['trail'] as String? ?? '').expand((l) => l).toList(),
  );

  final double x;
  final double y;
  final String text;
  final List<(double, double)> trail;
}

/// Where the telescope next to the camera points, in frame pixels (roadmap R5,
/// SPEC §7.5): the target's name from N.I.N.A., or null.
class TelescopeMark {
  TelescopeMark.fromJson(Map<String, dynamic> json)
    : x = (json['x'] as num).toDouble(),
      y = (json['y'] as num).toDouble(),
      target = json['target'] as String?;

  final double x;
  final double y;
  final String? target;
}

/// A cell of the night's sky brightness map over the picture (SPEC §6.3
/// `brightness_map`, roadmap L37): its outline in frame pixels, the value in
/// mag/arcsec², the hub's colour and a label ("SSW · 15–40°: 19,00").
class BrightnessCell {
  BrightnessCell.fromJson(Map<String, dynamic> json)
    : outline = parseSvgPath(
        json['path'] as String? ?? '',
      ).expand((l) => l).toList(),
      value = (json['value'] as num).toDouble(),
      argb = _hex(json['color'] as String? ?? ''),
      label = json['label'] as String? ?? '';

  static int _hex(String s) {
    final v = int.tryParse(s.replaceFirst('#', ''), radix: 16);
    return v == null || s.length != 7 ? 0xFF3987E5 : 0xFF000000 | v;
  }

  final List<(double, double)> outline;
  final double value;
  final int argb; // opaque; the painter makes it see-through
  final String label;
}

/// Polylines of an SVG path made of M and L commands only (what the hub draws).
List<List<(double, double)>> parseSvgPath(String d) {
  final out = <List<(double, double)>>[];
  final re = RegExp(r'([ML])\s*(-?[\d.]+)[ ,]+(-?[\d.]+)');
  for (final m in re.allMatches(d)) {
    final point = (double.parse(m.group(2)!), double.parse(m.group(3)!));
    if (m.group(1) == 'M' || out.isEmpty) {
      out.add([point]);
    } else {
      out.last.add(point);
    }
  }
  return out;
}

/// The hub's drawing for the live image (GET /cameras/{id}/sky-overlay).
class SkyOverlay {
  SkyOverlay.fromJson(Map<String, dynamic> json)
    : width = (json['width'] as num).toDouble(),
      height = (json['height'] as num).toDouble(),
      lines = parseSvgPath(json['lines'] as String? ?? ''),
      names = _marks(json['names']),
      cardinals = _marks(json['cardinals']),
      stars = _marks(json['stars']),
      grid = [
        for (final d in (json['grid'] as List<dynamic>? ?? const []))
          ...parseSvgPath(d as String),
      ],
      gridLabels = [
        ..._marks(json['grid_labels']),
        ..._marks(json['grid_cardinals']),
      ],
      planets = _marks(json['planets']),
      satellites = _marks(json['satellites']),
      aircraft = _marks(json['aircraft']),
      aircraftCredit = json['aircraft_credit'] as String?,
      balloons = _marks(json['balloons']),
      balloonsCredit = json['balloons_credit'] as String?,
      telescope = json['telescope'] is Map<String, dynamic>
          ? TelescopeMark.fromJson(json['telescope'] as Map<String, dynamic>)
          : null,
      brightnessNight =
          (json['brightness'] as Map<String, dynamic>?)?['night_id'] as String?,
      brightness = [
        for (final c
            in ((json['brightness'] as Map<String, dynamic>?)?['cells']
                    as List<dynamic>? ??
                const []))
          BrightnessCell.fromJson(c as Map<String, dynamic>),
      ];

  static List<SkyMark> _marks(Object? raw) => [
    for (final m in (raw as List<dynamic>? ?? const []))
      SkyMark.fromJson(m as Map<String, dynamic>),
  ];

  final double width;
  final double height;
  final List<List<(double, double)>> lines;
  final List<SkyMark> names;
  final List<SkyMark> cardinals;
  final List<SkyMark> stars;
  final List<List<(double, double)>> grid;
  final List<SkyMark> gridLabels;
  final List<SkyMark> planets;
  final List<SkyMark> satellites;
  final List<SkyMark> aircraft;
  final String? aircraftCredit;

  /// Weather balloons near the camera (draft B, app 1.5.0; older hubs: none).
  final List<SkyMark> balloons;
  final String? balloonsCredit;

  /// Where the telescope points (roadmap R5; older hubs and cameras: null).
  final TelescopeMark? telescope;

  /// The newest night's sky brightness per cell (L37; older hubs and cameras: none).
  final List<BrightnessCell> brightness;
  final String? brightnessNight;
}

/// A bright satellite on the globe (draft D, app 1.5.0): Earth-fixed positions in Earth
/// radii (x towards 0° E on the equator, z to the north pole).
class GlobeSatellite {
  GlobeSatellite.fromJson(Map<String, dynamic> json)
    : name = json['name'] as String? ?? '',
      now = _xyz(json['now']),
      track = [
        for (final p in (json['track'] as List<dynamic>? ?? const [])) _xyz(p),
      ],
      up = json['up'] as bool? ?? false,
      sunlit = json['sunlit'] as bool? ?? false,
      nakedEye = json['naked_eye'] as bool? ?? false,
      altitude = (json['altitude'] as num?)?.toDouble(),
      azimuth = (json['azimuth'] as num?)?.toDouble(),
      heightKm = (json['height_km'] as num?)?.toDouble();

  static (double, double, double) _xyz(Object? raw) {
    final l = raw as List<dynamic>;
    return (
      (l[0] as num).toDouble(),
      (l[1] as num).toDouble(),
      (l[2] as num).toDouble(),
    );
  }

  final String name;
  final (double, double, double) now;

  /// The path within 45 minutes either side, only for those above the camera's horizon
  /// at some time in it.
  final List<(double, double, double)> track;
  final bool up;
  final bool sunlit;
  final bool nakedEye;
  final double? altitude;
  final double? azimuth;
  final double? heightKm;
}

/// GET /cameras/{id}/satellites/globe: what the satellite globe draws.
class SatelliteGlobe {
  SatelliteGlobe.fromJson(Map<String, dynamic> json)
    : at = DateTime.parse(json['at'] as String),
      camera = GlobeSatellite._xyz(json['camera']),
      loaded = json['loaded'] as bool? ?? false,
      satellites = [
        for (final s in (json['satellites'] as List<dynamic>? ?? const []))
          GlobeSatellite.fromJson(s as Map<String, dynamic>),
      ];

  final DateTime at;
  final (double, double, double) camera;
  final bool loaded;
  final List<GlobeSatellite> satellites;
}

class SatelliteNow {
  SatelliteNow.fromJson(Map<String, dynamic> json)
    : name = json['name'] as String,
      altitude = (json['altitude'] as num).toDouble(),
      azimuth = (json['azimuth'] as num).toDouble(),
      heightKm = (json['height_km'] as num).toDouble(),
      sunlit = json['sunlit'] as bool,
      nakedEye = json['naked_eye'] as bool,
      inPicture = json['in_picture'] as bool;

  final String name;
  final double altitude;
  final double azimuth;
  final double heightKm;
  final bool sunlit;
  final bool nakedEye;
  final bool inPicture;
}

class SatellitePass {
  SatellitePass.fromJson(Map<String, dynamic> json)
    : name = json['name'] as String,
      start = DateTime.parse(json['start'] as String),
      end = DateTime.parse(json['end'] as String),
      topAltitude = (json['top_altitude'] as num).toDouble(),
      topAzimuth = (json['top_azimuth'] as num).toDouble(),
      startAzimuth = (json['start_azimuth'] as num).toDouble(),
      endAzimuth = (json['end_azimuth'] as num).toDouble();

  final String name;
  final DateTime start;
  final DateTime end;
  final double topAltitude;
  final double topAzimuth;
  final double startAzimuth;
  final double endAzimuth;
}

class SatelliteView {
  SatelliteView.fromJson(Map<String, dynamic> json)
    : located = json['located'] as bool? ?? false,
      loaded = json['loaded'] as bool? ?? false,
      now = [
        for (final s in (json['now'] as List<dynamic>? ?? const []))
          SatelliteNow.fromJson(s as Map<String, dynamic>),
      ],
      passes = [
        for (final s in (json['passes'] as List<dynamic>? ?? const []))
          SatellitePass.fromJson(s as Map<String, dynamic>),
      ];

  final bool located;
  final bool loaded;
  final List<SatelliteNow> now;
  final List<SatellitePass> passes;
}
