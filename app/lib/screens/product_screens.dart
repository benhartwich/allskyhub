// Night products (SPEC §5.2): keogram, startrails, deep stack, timelapse, panorama and
// starogram of one night.

import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:share_plus/share_plus.dart';
import 'package:video_player/video_player.dart';

import '../api/hub_client.dart';
import '../l10n.dart';
import 'night_sights.dart';
import 'timelapse_player.dart';

Map<String, String> get productTitles => {
  'keogram': tr('Keogramm', 'Keogram'),
  'startrails': tr('Sternspuren', 'Star trails'),
  'timelapse': tr('Zeitraffer', 'Timelapse'),
  'day_timelapse': tr('Zeitraffer am Tag', 'Daytime timelapse'),
  'day_keogram': tr('Keogramm am Tag', 'Daytime keogram'),
  'deepstack': tr('Milchstraße (Tiefenstapel)', 'Milky Way (deep stack)'),
  'panorama': tr('Panorama', 'Panorama'),
  'starogram': tr('Sternspuren-Video', 'Star trails video'),
};

/// Hands a downloaded product file to the phone's share sheet; replaced in tests.
typedef ShareProduct =
    Future<void> Function(String path, String mimeType, Rect? origin);

Future<void> shareProduct(String path, String mimeType, Rect? origin) async {
  await SharePlus.instance.share(
    ShareParams(
      files: [XFile(path, mimeType: mimeType)],
      sharePositionOrigin: origin,
    ),
  );
}

const _sharePrefix = 'allskyhub-share-';

/// A fresh folder in the app's temp directory for one shared file. The receiving app
/// may read the file after the share sheet closed, so it stays until the next share,
/// which removes the earlier folders.
Future<Directory> shareFolder({Directory? temp}) async {
  final base = temp ?? Directory.systemTemp;
  await for (final entry in base.list()) {
    if (entry is Directory &&
        entry.path
            .split(Platform.pathSeparator)
            .last
            .startsWith(_sharePrefix)) {
      try {
        await entry.delete(recursive: true);
      } on FileSystemException {
        // still in use or already gone: the next share tries again
      }
    }
  }
  return base.createTemp(_sharePrefix);
}

String formatSize(int bytes) {
  if (bytes >= 1024 * 1024) {
    return '${(bytes / (1024 * 1024)).toStringAsFixed(1)} MB';
  }
  return '${(bytes / 1024).ceil()} KB';
}

String formatDuration(double seconds) {
  final s = seconds.round();
  return '${s ~/ 60}:${(s % 60).toString().padLeft(2, '0')}';
}

/// Asks the hub for a product until it has it (it fetches it from the camera meanwhile).
class ProductFetcher {
  ProductFetcher(
    this.client,
    this.cameraId,
    this.nightId,
    this.name, {
    this.interval = const Duration(seconds: 3),
    this.timeout = const Duration(minutes: 15),
  });

  final HubClient client;
  final String cameraId;
  final String nightId;
  final String name;
  final Duration interval;
  final Duration timeout;
  bool _cancelled = false;

  void cancel() => _cancelled = true;

  /// True when the product is available, false when cancelled or timed out.
  Future<bool> run() async {
    final deadline = DateTime.now().add(timeout);
    while (!_cancelled && DateTime.now().isBefore(deadline)) {
      if (await client.ensureProduct(cameraId, nightId, name)) return true;
      await Future<void>.delayed(interval);
    }
    return false;
  }
}

/// The products row above a night's thumbnails.
class ProductStrip extends StatelessWidget {
  const ProductStrip({
    super.key,
    required this.client,
    required this.cameraId,
    required this.nightId,
    required this.products,
  });

  final HubClient client;
  final String cameraId;
  final String nightId;
  final List<Product> products;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: 150,
      child: ListView(
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.all(8),
        children: [
          for (final product in products)
            Padding(
              padding: const EdgeInsets.only(right: 8),
              child: SizedBox(
                width: 180,
                child: Card(
                  key: ValueKey(product.name),
                  clipBehavior: Clip.antiAlias,
                  margin: EdgeInsets.zero,
                  child: InkWell(
                    onTap: () => Navigator.of(context).push(
                      MaterialPageRoute<void>(
                        builder: (_) => product.isVideo
                            ? TimelapseScreen(
                                client: client,
                                cameraId: cameraId,
                                nightId: nightId,
                                product: product,
                              )
                            : ProductImageScreen(
                                client: client,
                                cameraId: cameraId,
                                nightId: nightId,
                                product: product,
                              ),
                      ),
                    ),
                    child: Stack(
                      fit: StackFit.expand,
                      children: [
                        if (product.hasThumb)
                          Image.network(
                            client
                                .productUrl(
                                  cameraId,
                                  nightId,
                                  product.name,
                                  thumb: true,
                                )
                                .toString(),
                            headers: client.authHeaders,
                            fit: BoxFit.cover,
                            errorBuilder: (_, _, _) =>
                                const ColoredBox(color: Colors.black),
                          )
                        else
                          const ColoredBox(color: Colors.black),
                        if (product.isVideo)
                          const Center(
                            child: Icon(
                              Icons.play_circle_outline,
                              size: 48,
                              color: Colors.white,
                            ),
                          ),
                        Positioned(
                          left: 0,
                          right: 0,
                          bottom: 0,
                          child: ColoredBox(
                            color: Colors.black54,
                            child: Padding(
                              padding: const EdgeInsets.symmetric(
                                horizontal: 8,
                                vertical: 4,
                              ),
                              child: Text(
                                '${productTitles[product.kind] ?? product.kind}'
                                '${product.durationS != null ? ' · ${formatDuration(product.durationS!)}' : ''}'
                                ' · ${formatSize(product.size)}',
                                style: const TextStyle(
                                  color: Colors.white,
                                  fontSize: 12,
                                ),
                              ),
                            ),
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }
}

/// Shared waiting state: the hub fetches the product from the camera.
mixin _FetchesProduct<T extends StatefulWidget> on State<T> {
  ProductFetcher? _fetcher;
  bool ready = false;
  String? error;
  bool sharing = false;

  /// The share button for the app bar, once the hub has the file (roadmap R7).
  Widget shareButton(
    HubClient client,
    String cameraId,
    String nightId,
    Product product,
    ShareProduct share,
  ) => Builder(
    builder: (context) => IconButton(
      key: const Key('share-product'),
      tooltip: tr('Teilen', 'Share'),
      icon: sharing
          ? const SizedBox(
              width: 20,
              height: 20,
              child: CircularProgressIndicator(strokeWidth: 2),
            )
          : const Icon(Icons.share),
      onPressed: !ready || sharing
          ? null
          : () async {
              final box = context.findRenderObject() as RenderBox?;
              final origin = box == null
                  ? null
                  : box.localToGlobal(Offset.zero) & box.size;
              final messenger = ScaffoldMessenger.of(context);
              setState(() => sharing = true);
              try {
                final name =
                    '${product.kind}-$nightId.${product.name.split('.').last}';
                final file = File(
                  '${(await shareFolder()).path}${Platform.pathSeparator}$name',
                );
                await client.downloadProduct(
                  cameraId,
                  nightId,
                  product.name,
                  file,
                );
                await share(file.path, product.contentType, origin);
              } on Exception {
                messenger.showSnackBar(
                  SnackBar(
                    content: Text(
                      tr('Teilen hat nicht geklappt.', 'Sharing did not work.'),
                    ),
                  ),
                );
              } finally {
                if (mounted) setState(() => sharing = false);
              }
            },
    ),
  );

  Future<void> fetch(
    HubClient client,
    String cameraId,
    String nightId,
    Product product,
  ) async {
    if (product.hasFull) {
      setState(() => ready = true);
      return;
    }
    final fetcher = ProductFetcher(client, cameraId, nightId, product.name);
    _fetcher = fetcher;
    try {
      final ok = await fetcher.run();
      if (!mounted) return;
      setState(() {
        ready = ok;
        error = ok
            ? null
            : tr(
                'Die Kamera hat die Datei nicht rechtzeitig geliefert.',
                'The camera did not deliver the file in time.',
              );
      });
    } on HubException catch (e) {
      if (!mounted) return;
      setState(
        () => error = e.statusCode == 404
            ? tr(
                'Die Kamera ist offline. Die Datei kommt, sobald sie wieder verbunden ist.',
                'The camera is offline. The file comes as soon as it is connected again.',
              )
            : tr(
                'Die Datei konnte nicht geladen werden (${e.statusCode}).',
                'The file could not be loaded (${e.statusCode}).',
              ),
      );
    }
  }

  @override
  void dispose() {
    _fetcher?.cancel();
    super.dispose();
  }

  Widget waiting(Product product) => Center(
    child: Padding(
      padding: const EdgeInsets.all(32),
      child: error != null
          ? Text(
              error!,
              textAlign: TextAlign.center,
              style: const TextStyle(color: Colors.white70),
            )
          : Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                const CircularProgressIndicator(),
                const SizedBox(height: 16),
                Text(
                  tr(
                    'Wird von der Kamera geholt … (${formatSize(product.size)})',
                    'Fetching from the camera … (${formatSize(product.size)})',
                  ),
                  textAlign: TextAlign.center,
                  style: const TextStyle(color: Colors.white70),
                ),
              ],
            ),
    ),
  );
}

class ProductImageScreen extends StatefulWidget {
  const ProductImageScreen({
    super.key,
    required this.client,
    required this.cameraId,
    required this.nightId,
    required this.product,
    this.share = shareProduct,
  });

  final HubClient client;
  final String cameraId;
  final String nightId;
  final Product product;
  final ShareProduct share;

  @override
  State<ProductImageScreen> createState() => _ProductImageScreenState();
}

class _ProductImageScreenState extends State<ProductImageScreen>
    with _FetchesProduct<ProductImageScreen> {
  final _zoom = TransformationController();
  NightSights? _sights;
  bool _named = false;

  @override
  void initState() {
    super.initState();
    fetch(widget.client, widget.cameraId, widget.nightId, widget.product);
    if (widget.product.kind == 'deepstack') _loadSights();
  }

  Future<void> _loadSights() async {
    try {
      final found = await widget.client.sights(widget.cameraId, widget.nightId);
      if (mounted) setState(() => _sights = found);
    } on Exception {
      // The picture stands on its own; without names there are just no buttons.
    }
  }

  @override
  void dispose() {
    _zoom.dispose();
    super.dispose();
  }

  Widget _picture() {
    final image = Image.network(
      widget.client
          .productUrl(widget.cameraId, widget.nightId, widget.product.name)
          .toString(),
      headers: widget.client.authHeaders,
      fit: BoxFit.contain,
      errorBuilder: (_, _, _) => Text(
        tr(
          'Das Bild konnte nicht geladen werden.',
          'The image could not be loaded.',
        ),
        style: const TextStyle(color: Colors.white70),
      ),
    );
    final sights = _sights;
    if (sights == null) return image;
    // The hub's picture is a square, like the names' places.
    return AspectRatio(
      aspectRatio: 1,
      child: Stack(
        fit: StackFit.expand,
        children: [
          image,
          if (_named)
            CustomPaint(
              key: const Key('sights'),
              painter: SightsPainter(sights, _zoom),
            ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    backgroundColor: Colors.black,
    appBar: AppBar(
      backgroundColor: Colors.black,
      foregroundColor: Colors.white,
      title: Text(productTitles[widget.product.kind] ?? widget.product.kind),
      actions: [
        if (_sights case final sights? when ready) ...[
          IconButton(
            key: const Key('sights-toggle'),
            tooltip: tr('Beschriftung', 'Names'),
            isSelected: _named,
            icon: const Icon(Icons.label_outline),
            selectedIcon: const Icon(Icons.label),
            onPressed: () => setState(() => _named = !_named),
          ),
          IconButton(
            key: const Key('sights-list'),
            tooltip: tr('Das ist zu sehen', 'What it shows'),
            icon: const Icon(Icons.list),
            onPressed: () => showSightsList(context, sights),
          ),
        ],
        shareButton(
          widget.client,
          widget.cameraId,
          widget.nightId,
          widget.product,
          widget.share,
        ),
      ],
    ),
    body: !ready
        ? waiting(widget.product)
        : InteractiveViewer(
            maxScale: 8,
            transformationController: _zoom,
            child: Center(child: _picture()),
          ),
  );
}

class TimelapseScreen extends StatefulWidget {
  const TimelapseScreen({
    super.key,
    required this.client,
    required this.cameraId,
    required this.nightId,
    required this.product,
    this.share = shareProduct,
  });

  final HubClient client;
  final String cameraId;
  final String nightId;
  final Product product;
  final ShareProduct share;

  @override
  State<TimelapseScreen> createState() => _TimelapseScreenState();
}

class _TimelapseScreenState extends State<TimelapseScreen>
    with _FetchesProduct<TimelapseScreen> {
  VideoPlayerController? _video;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    await fetch(widget.client, widget.cameraId, widget.nightId, widget.product);
    if (!ready || !mounted) return;
    // Streams with HTTP range requests, so it starts before the whole file is loaded.
    final video = VideoPlayerController.networkUrl(
      widget.client.productUrl(
        widget.cameraId,
        widget.nightId,
        widget.product.name,
      ),
      httpHeaders: widget.client.authHeaders,
    );
    _video = video;
    try {
      await video.initialize();
      await video.setLooping(true);
      await video.play();
    } on Exception {
      if (mounted) {
        setState(
          () => error = tr(
            'Das Video konnte nicht abgespielt werden.',
            'The video could not be played.',
          ),
        );
      }
      return;
    }
    if (mounted) setState(() {});
  }

  @override
  void dispose() {
    _video?.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final video = _video;
    final playing = video != null && video.value.isInitialized;
    return Scaffold(
      backgroundColor: Colors.black,
      appBar: AppBar(
        backgroundColor: Colors.black,
        foregroundColor: Colors.white,
        title: Text(productTitles[widget.product.kind] ?? widget.product.kind),
        actions: [
          shareButton(
            widget.client,
            widget.cameraId,
            widget.nightId,
            widget.product,
            widget.share,
          ),
        ],
      ),
      body: !playing || error != null
          ? (error == null && ready
                ? const Center(child: CircularProgressIndicator())
                : waiting(widget.product))
          : TimelapsePlayer(video: video),
    );
  }
}
