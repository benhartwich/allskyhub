// The camera's Milky Way pictures (deep stacks, SPEC §5.2): the newest as a card on the
// camera's page, whatever night it is from, and all of them on a page of their own.

import 'package:flutter/material.dart';

import '../api/hub_client.dart';
import '../l10n.dart';
import 'measurements_screen.dart' show nightTitle;
import 'night_sights.dart';
import 'product_screens.dart';

/// "Andromedagalaxie, Plejaden und 9 weitere"; null when nothing clear was found.
String? milkyWayFinds(MilkyWayPicture p) {
  if (p.finds.isEmpty) return null;
  final named = p.finds.join(', ');
  if (p.more == 0) return named;
  return tr(
    '$named und ${p.more} ${p.more == 1 ? 'weiteres' : 'weitere'}',
    '$named and ${p.more} more',
  );
}

String _from(MilkyWayPicture p) => [
  nightTitle(p.nightId),
  if (p.frames case final n?) tr('aus $n Aufnahmen', 'from $n frames'),
].join(' · ');

void _open(
  BuildContext context,
  HubClient client,
  String cameraId,
  MilkyWayPicture p,
) => Navigator.of(context).push(
  MaterialPageRoute<void>(
    builder: (_) => ProductImageScreen(
      client: client,
      cameraId: cameraId,
      nightId: p.nightId,
      product: p.product,
    ),
  ),
);

class _Picture extends StatelessWidget {
  const _Picture(this.client, this.cameraId, this.picture, {this.thumb = true});

  final HubClient client;
  final String cameraId;
  final MilkyWayPicture picture;
  final bool thumb;

  @override
  Widget build(BuildContext context) => AspectRatio(
    aspectRatio: 1,
    child: ColoredBox(
      color: Colors.black,
      child: Image.network(
        client
            .productUrl(
              cameraId,
              picture.nightId,
              picture.product.name,
              thumb: thumb
                  ? picture.product.hasThumb
                  : !picture.product.hasFull,
            )
            .toString(),
        headers: client.authHeaders,
        fit: BoxFit.contain,
        errorBuilder: (_, _, _) => const SizedBox(),
      ),
    ),
  );
}

class MilkyWayCard extends StatefulWidget {
  const MilkyWayCard({super.key, required this.client, required this.cameraId});

  final HubClient client;
  final String cameraId;

  @override
  State<MilkyWayCard> createState() => _MilkyWayCardState();
}

class _MilkyWayCardState extends State<MilkyWayCard> {
  List<MilkyWayPicture> _pictures = const [];

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final found = await widget.client.milkyWay(widget.cameraId);
      if (mounted) setState(() => _pictures = found);
    } on Object {
      // Older hub or offline: no card.
    }
  }

  @override
  Widget build(BuildContext context) {
    if (_pictures.isEmpty) return const SizedBox();
    final newest = _pictures.first;
    final theme = Theme.of(context);
    void open() => _open(context, widget.client, widget.cameraId, newest);
    return Card(
      key: const Key('milky-way'),
      margin: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
      clipBehavior: Clip.antiAlias,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          InkWell(
            onTap: open,
            child: _Picture(
              widget.client,
              widget.cameraId,
              newest,
              thumb: false,
            ),
          ),
          Padding(
            padding: const EdgeInsets.all(16),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  tr('Milchstraße', 'Milky Way'),
                  style: theme.textTheme.titleMedium,
                ),
                const SizedBox(height: 4),
                Text(_from(newest), style: theme.textTheme.bodySmall),
                if (milkyWayFinds(newest) case final finds?) ...[
                  const SizedBox(height: 8),
                  Text(tr('Zu sehen: $finds', 'Shows: $finds')),
                ],
                const SizedBox(height: 12),
                Wrap(
                  spacing: 8,
                  runSpacing: 8,
                  children: [
                    FilledButton(
                      key: const Key('milky-way-open'),
                      onPressed: open,
                      child: Text(tr('Ansehen', 'View')),
                    ),
                    if (_pictures.length > 1)
                      OutlinedButton(
                        key: const Key('milky-way-all'),
                        onPressed: () => Navigator.of(context).push(
                          MaterialPageRoute<void>(
                            builder: (_) => MilkyWayScreen(
                              client: widget.client,
                              cameraId: widget.cameraId,
                              pictures: _pictures,
                            ),
                          ),
                        ),
                        child: Text(tr('Frühere Nächte', 'Earlier nights')),
                      ),
                  ],
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }
}

class MilkyWayScreen extends StatelessWidget {
  const MilkyWayScreen({
    super.key,
    required this.client,
    required this.cameraId,
    required this.pictures,
  });

  final HubClient client;
  final String cameraId;
  final List<MilkyWayPicture> pictures;

  @override
  Widget build(BuildContext context) {
    final small = Theme.of(context).textTheme.bodySmall;
    return Scaffold(
      appBar: AppBar(title: Text(tr('Milchstraße', 'Milky Way'))),
      body: ListView.builder(
        padding: const EdgeInsets.symmetric(vertical: 8),
        itemCount: pictures.length,
        itemBuilder: (context, i) {
          final p = pictures[i];
          final finds = milkyWayFinds(p);
          return Card(
            key: ValueKey(p.nightId),
            margin: const EdgeInsets.symmetric(horizontal: 16, vertical: 6),
            clipBehavior: Clip.antiAlias,
            child: InkWell(
              onTap: () => _open(context, client, cameraId, p),
              child: Row(
                children: [
                  SizedBox(width: 120, child: _Picture(client, cameraId, p)),
                  Expanded(
                    child: Padding(
                      padding: const EdgeInsets.all(12),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(nightTitle(p.nightId)),
                          if (p.frames case final n?)
                            Text(
                              tr('aus $n Aufnahmen', 'from $n frames'),
                              style: small,
                            ),
                          if (finds != null)
                            Text(
                              finds,
                              style: small,
                              maxLines: 3,
                              overflow: TextOverflow.ellipsis,
                            ),
                        ],
                      ),
                    ),
                  ),
                ],
              ),
            ),
          );
        },
      ),
    );
  }
}

/// The picture a public camera shows its guests, with the names over it on request.
class GuestMilkyWay extends StatefulWidget {
  const GuestMilkyWay({
    super.key,
    required this.picture,
    required this.url,
    required this.onTap,
  });

  final PublicMilkyWay picture;
  final String url;
  final VoidCallback onTap;

  @override
  State<GuestMilkyWay> createState() => _GuestMilkyWayState();
}

class _GuestMilkyWayState extends State<GuestMilkyWay> {
  final _zoom = TransformationController();
  bool _named = false;

  @override
  void dispose() {
    _zoom.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final p = widget.picture;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        GestureDetector(
          onTap: widget.onTap,
          child: AspectRatio(
            aspectRatio: 1,
            child: Stack(
              fit: StackFit.expand,
              children: [
                Image.network(
                  widget.url,
                  fit: BoxFit.contain,
                  errorBuilder: (_, _, _) => const SizedBox(),
                ),
                if (_named)
                  CustomPaint(
                    key: const Key('sights'),
                    painter: SightsPainter(p.sights, _zoom),
                  ),
              ],
            ),
          ),
        ),
        const SizedBox(height: 8),
        Text(
          [
            nightTitle(p.nightId),
            if (p.frames case final n?)
              tr('aus $n Aufnahmen', 'from $n frames'),
          ].join(' · '),
          style: Theme.of(context).textTheme.bodySmall,
        ),
        const SizedBox(height: 8),
        Wrap(
          spacing: 8,
          runSpacing: 8,
          children: [
            FilterChip(
              key: const Key('sights-toggle'),
              label: Text(tr('Beschriftung', 'Names')),
              selected: _named,
              onSelected: (on) => setState(() => _named = on),
            ),
            ActionChip(
              key: const Key('sights-list'),
              label: Text(tr('Das ist zu sehen', 'What it shows')),
              onPressed: () => showSightsList(context, p.sights),
            ),
          ],
        ),
      ],
    );
  }
}
