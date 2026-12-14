import 'package:flutter/material.dart';
import 'package:intl/intl.dart';
import 'package:url_launcher/url_launcher.dart';

double? _number(dynamic value) {
  final number = value is num ? value.toDouble() : double.tryParse('$value');
  return number != null && number.isFinite ? number : null;
}

String _rate(dynamic value) {
  final number = _number(value);
  return number == null ? 'Not available' : '${number.toStringAsFixed(2)}%';
}

String _date(dynamic value) {
  final date = DateTime.tryParse('$value');
  return date == null ? 'Not available' : DateFormat('d MMM yyyy').format(date);
}

class FixedIncomeFeed {
  FixedIncomeFeed.fromJson(Map<String, dynamic> json)
    : status = json['status'] as String? ?? 'unavailable',
      updatedAt = json['updated_at'] as String?,
      rows = (json['data'] as List? ?? [])
          .whereType<Map>()
          .map((row) => Map<String, dynamic>.from(row))
          .toList();
  final String status;
  final String? updatedAt;
  final List<Map<String, dynamic>> rows;
}

class FixedIncomeBundle {
  FixedIncomeBundle.fromJson(Map<String, dynamic> json)
    : bonds = FixedIncomeFeed.fromJson(
        Map<String, dynamic>.from(json['bonds'] as Map? ?? {}),
      ),
      auctions = FixedIncomeFeed.fromJson(
        Map<String, dynamic>.from(json['auctions'] as Map? ?? {}),
      );
  final FixedIncomeFeed bonds, auctions;

  List<Map<String, dynamic>> get bills =>
      auctions.rows.where((row) => row['instrument_type'] == 'tbill').toList()
        ..sort((a, b) {
          final date = '${b['auction_date']}'.compareTo('${a['auction_date']}');
          return date != 0
              ? date
              : (_number(a['tenor_days']) ?? 0).compareTo(
                  _number(b['tenor_days']) ?? 0,
                );
        });

  List<Map<String, dynamic>> get latestBills {
    final rows = bills;
    return rows.isEmpty
        ? rows
        : rows
              .where((r) => r['auction_date'] == rows.first['auction_date'])
              .toList();
  }
}

const _emerald = Color(0xFF087F68);
const _blue = Color(0xFF2369C8);
const _amber = Color(0xFF946100);

Color _ink(BuildContext context, Color color) {
  if (Theme.of(context).brightness != Brightness.dark) return color;
  if (color == _emerald) return const Color(0xFF65E3BF);
  if (color == _blue) return const Color(0xFF8CBAFF);
  return const Color(0xFFF0C56B);
}

String bondCategory(Map<String, dynamic> row) => switch (row['bond_type']) {
  'eurobond' => 'Eurobonds',
  'sukuk' => 'Sukuk',
  'corporate' => 'Corporate',
  'govt_local' =>
    row['issuer_type'] == 'sovereign' ? 'FGN bonds' : 'State bonds',
  _ => 'Other',
};

void openFixedIncome(
  BuildContext context,
  Future<FixedIncomeBundle> Function() load, {
  bool bonds = false,
}) {
  Navigator.of(context).push(
    MaterialPageRoute<void>(
      builder: (_) => FixedIncomeScreen(load: load, initiallyBonds: bonds),
    ),
  );
}

class FixedIncomePreview extends StatelessWidget {
  const FixedIncomePreview({
    super.key,
    required this.future,
    required this.load,
  });
  final Future<FixedIncomeBundle> future;
  final Future<FixedIncomeBundle> Function() load;

  @override
  Widget build(BuildContext context) => FutureBuilder<FixedIncomeBundle>(
    future: future,
    builder: (context, snapshot) {
      final bundle = snapshot.data;
      final bills = bundle?.latestBills ?? [];
      final dark = Theme.of(context).brightness == Brightness.dark;
      return DecoratedBox(
        decoration: BoxDecoration(
          color: dark ? const Color(0xFF142E29) : const Color(0xFFE0F6EF),
          border: const Border(left: BorderSide(color: _emerald, width: 4)),
        ),
        child: Padding(
          padding: const EdgeInsets.all(20),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Wrap(
                spacing: 16,
                runSpacing: 12,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  const Icon(
                    Icons.account_balance_outlined,
                    color: _emerald,
                    size: 30,
                  ),
                  Text(
                    'Treasury bills & bonds',
                    style: Theme.of(context).textTheme.titleLarge?.copyWith(
                      fontWeight: FontWeight.w800,
                    ),
                  ),
                  TextButton.icon(
                    onPressed: () => openFixedIncome(context, load),
                    icon: const Icon(Icons.arrow_forward),
                    label: const Text('Explore fixed income'),
                  ),
                ],
              ),
              const SizedBox(height: 12),
              if (snapshot.connectionState == ConnectionState.waiting &&
                  bundle == null)
                const LinearProgressIndicator()
              else if (bills.isNotEmpty) ...[
                Text(
                  'CBN auction results · ${_date(bills.first['auction_date'])}',
                ),
                if (bundle!.auctions.status != 'current')
                  const Text('Saved data · awaiting refresh'),
                const SizedBox(height: 16),
                Wrap(
                  spacing: 36,
                  runSpacing: 16,
                  children: bills
                      .map(
                        (row) => InkWell(
                          onTap: () => openFixedIncome(context, load),
                          child: Padding(
                            padding: const EdgeInsets.symmetric(vertical: 8),
                            child: Column(
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Text(
                                  '${row['tenor_days']} days',
                                  style: const TextStyle(
                                    fontWeight: FontWeight.w600,
                                  ),
                                ),
                                Text(
                                  _rate(row['stop_rate']),
                                  style: TextStyle(
                                    fontSize: 28,
                                    fontWeight: FontWeight.w800,
                                    color: dark
                                        ? const Color(0xFF65E3BF)
                                        : _emerald,
                                  ),
                                ),
                                const Text('Stop rate'),
                              ],
                            ),
                          ),
                        ),
                      )
                      .toList(),
                ),
              ] else
                Text(
                  snapshot.hasError
                      ? 'Fixed-income data is temporarily unavailable.'
                      : 'Auction results are awaiting a data refresh.',
                ),
              const SizedBox(height: 12),
              TextButton.icon(
                onPressed: () => openFixedIncome(context, load, bonds: true),
                icon: const Icon(Icons.receipt_long_outlined),
                label: const Text('FGN bonds, Eurobonds & Sukuk'),
              ),
            ],
          ),
        ),
      );
    },
  );
}

class FixedIncomeScreen extends StatefulWidget {
  const FixedIncomeScreen({
    super.key,
    required this.load,
    this.initiallyBonds = false,
  });
  final Future<FixedIncomeBundle> Function() load;
  final bool initiallyBonds;
  @override
  State<FixedIncomeScreen> createState() => _FixedIncomeScreenState();
}

class _FixedIncomeScreenState extends State<FixedIncomeScreen> {
  late Future<FixedIncomeBundle> future = widget.load();
  late bool bonds = widget.initiallyBonds;
  String category = 'All bonds',
      currency = 'All currencies',
      query = '',
      auction = 'Latest auction';
  bool includeMatured = false;

  Future<void> refresh() async {
    setState(() {
      future = widget.load();
    });
    try {
      await future;
    } catch (_) {
      /* The error state provides retry. */
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: const Text('Fixed income'),
      actions: [
        IconButton(
          tooltip: 'Refresh saved market data',
          onPressed: refresh,
          icon: const Icon(Icons.refresh),
        ),
      ],
    ),
    body: FutureBuilder<FixedIncomeBundle>(
      future: future,
      builder: (context, snapshot) {
        if (!snapshot.hasData) {
          if (snapshot.connectionState == ConnectionState.waiting) {
            return const Center(child: CircularProgressIndicator());
          }
          return Center(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                const Text('Fixed-income data could not be loaded.'),
                TextButton.icon(
                  onPressed: refresh,
                  icon: const Icon(Icons.refresh),
                  label: const Text('Try again'),
                ),
              ],
            ),
          );
        }
        final data = snapshot.data!;
        final feed = bonds ? data.bonds : data.auctions;
        final dates = data.bills
            .map((r) => '${r['auction_date']}')
            .toSet()
            .toList();
        final selectedDate = dates.contains(auction)
            ? auction
            : 'Latest auction';
        final today = DateFormat('yyyy-MM-dd').format(DateTime.now());
        final currencies =
            data.bonds.rows.map((r) => '${r['currency']}').toSet().toList()
              ..sort();
        final selectedCurrency = currencies.contains(currency)
            ? currency
            : 'All currencies';
        final rows = bonds
            ? data.bonds.rows
                  .where(
                    (row) =>
                        (category == 'All bonds' ||
                            bondCategory(row) == category) &&
                        (selectedCurrency == 'All currencies' ||
                            row['currency'] == selectedCurrency) &&
                        (includeMatured ||
                            row['maturity_date'] == null ||
                            '${row['maturity_date']}'.compareTo(today) >= 0) &&
                        '${row['name']} ${row['ticker']} ${row['issuer']}'
                            .toLowerCase()
                            .contains(query.toLowerCase()),
                  )
                  .toList()
            : selectedDate == 'Latest auction'
            ? data.latestBills
            : data.bills
                  .where((r) => r['auction_date'] == selectedDate)
                  .toList();
        if (bonds) {
          rows.sort(
            (a, b) => '${a['maturity_date'] ?? '9999'} ${a['ticker']}'
                .compareTo('${b['maturity_date'] ?? '9999'} ${b['ticker']}'),
          );
        }
        return RefreshIndicator(
          onRefresh: refresh,
          child: ListView(
            physics: const AlwaysScrollableScrollPhysics(),
            padding: const EdgeInsets.all(20),
            children: [
              Align(
                alignment: Alignment.topCenter,
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 1200),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        bonds ? 'The bond market' : 'Treasury bill auctions',
                        style: Theme.of(context).textTheme.headlineMedium
                            ?.copyWith(fontWeight: FontWeight.w800),
                      ),
                      const SizedBox(height: 8),
                      Text(
                        bonds
                            ? 'NGX · FGN, Eurobonds, Sukuk & corporate debt'
                            : 'CBN · Nigerian Treasury bills',
                      ),
                      const SizedBox(height: 20),
                      SizedBox(
                        width: 440,
                        child: SegmentedButton<bool>(
                          segments: const [
                            ButtonSegment(
                              value: false,
                              icon: Icon(Icons.schedule),
                              label: Text('Treasury bills'),
                            ),
                            ButtonSegment(
                              value: true,
                              icon: Icon(Icons.account_balance_outlined),
                              label: Text('Bonds'),
                            ),
                          ],
                          selected: {bonds},
                          onSelectionChanged: (v) =>
                              setState(() => bonds = v.single),
                        ),
                      ),
                      const SizedBox(height: 20),
                      if (snapshot.hasError)
                        const Text(
                          'Refresh failed. Showing previously loaded data.',
                        ),
                      if (snapshot.connectionState == ConnectionState.waiting)
                        const LinearProgressIndicator(),
                      _FeedStatus(feed: feed),
                      const SizedBox(height: 20),
                      if (bonds) ...[
                        TextFormField(
                          initialValue: query,
                          decoration: const InputDecoration(
                            labelText: 'Search issuer or bond',
                            prefixIcon: Icon(Icons.search),
                          ),
                          onChanged: (v) => setState(() => query = v),
                        ),
                        const SizedBox(height: 16),
                        Wrap(
                          spacing: 12,
                          runSpacing: 12,
                          children: [
                            _menu(
                              'Bond type',
                              category,
                              const [
                                'All bonds',
                                'FGN bonds',
                                'Eurobonds',
                                'Sukuk',
                                'Corporate',
                                'State bonds',
                                'Other',
                              ],
                              (v) => setState(() => category = v),
                            ),
                            _menu(
                              'Currency',
                              currencies.contains(currency)
                                  ? currency
                                  : 'All currencies',
                              ['All currencies', ...currencies],
                              (v) => setState(() => currency = v),
                            ),
                          ],
                        ),
                        CheckboxListTile(
                          contentPadding: EdgeInsets.zero,
                          title: const Text('Include matured bonds'),
                          value: includeMatured,
                          onChanged: (v) => setState(() => includeMatured = v!),
                        ),
                      ] else ...[
                        _menu(
                          'Auction date',
                          selectedDate,
                          ['Latest auction', ...dates],
                          (v) => setState(() => auction = v),
                          dateLabels: true,
                        ),
                        const SizedBox(height: 16),
                        if (rows.isNotEmpty)
                          Text(
                            'Auction results · ${_date(rows.first['auction_date'])}',
                            style: Theme.of(context).textTheme.titleMedium
                                ?.copyWith(fontWeight: FontWeight.w700),
                          ),
                        const SizedBox(height: 16),
                      ],
                      if (rows.isEmpty)
                        Padding(
                          padding: const EdgeInsets.symmetric(vertical: 40),
                          child: Text(
                            feed.status == 'unavailable'
                                ? 'Data has not been synced yet.'
                                : 'No ${bonds ? 'bonds' : 'Treasury bills'} match this selection.',
                          ),
                        )
                      else
                        LayoutBuilder(
                          builder: (context, box) {
                            final columns = box.maxWidth >= 1000
                                ? 3
                                : box.maxWidth >= 640
                                ? 2
                                : 1;
                            final width =
                                (box.maxWidth - 16 * (columns - 1)) / columns;
                            return Wrap(
                              spacing: 16,
                              runSpacing: 16,
                              children: rows
                                  .map(
                                    (row) => SizedBox(
                                      width: width,
                                      child: bonds
                                          ? _BondCard(row: row)
                                          : _BillCard(row: row),
                                    ),
                                  )
                                  .toList(),
                            );
                          },
                        ),
                      const SizedBox(height: 24),
                      Text(
                        'Market information only, not financial advice or an offer to invest. Historical auction rates are not guaranteed future returns.',
                        style: Theme.of(context).textTheme.bodyMedium?.copyWith(
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                      const SizedBox(height: 16),
                    ],
                  ),
                ),
              ),
            ],
          ),
        );
      },
    ),
  );

  Widget _menu(
    String label,
    String selected,
    List<String> options,
    ValueChanged<String> change, {
    bool dateLabels = false,
  }) => SizedBox(
    width: 260,
    child: DropdownButtonFormField<String>(
      initialValue: selected,
      key: ValueKey('$label:$selected'),
      isExpanded: true,
      decoration: InputDecoration(
        labelText: label,
        border: const OutlineInputBorder(),
      ),
      items: options
          .map(
            (v) => DropdownMenuItem(
              value: v,
              child: Text(dateLabels && v != 'Latest auction' ? _date(v) : v),
            ),
          )
          .toList(),
      onChanged: (v) {
        if (v != null) change(v);
      },
    ),
  );
}

class _FeedStatus extends StatelessWidget {
  const _FeedStatus({required this.feed});
  final FixedIncomeFeed feed;
  @override
  Widget build(BuildContext context) => Wrap(
    spacing: 8,
    runSpacing: 6,
    crossAxisAlignment: WrapCrossAlignment.center,
    children: [
      Icon(
        feed.status == 'current' ? Icons.check_circle_outline : Icons.history,
        size: 18,
        color: feed.status == 'current' ? _emerald : _amber,
      ),
      Text(
        feed.status == 'unavailable'
            ? 'Awaiting first sync'
            : '${feed.status == 'stale' ? 'Saved data' : 'Feed updated'} · ${_date(feed.updatedAt)}',
        style: const TextStyle(fontWeight: FontWeight.w600),
      ),
      if (feed.status == 'stale') const Text('Refresh pending'),
    ],
  );
}

class _BillCard extends StatelessWidget {
  const _BillCard({required this.row});
  final Map<String, dynamic> row;
  @override
  Widget build(BuildContext context) {
    final days = _number(row['tenor_days']) ?? 0;
    final color = _ink(
      context,
      days <= 91
          ? _emerald
          : days <= 182
          ? _blue
          : _amber,
    );
    return _InstrumentCard(
      color: color,
      children: [
        Row(
          children: [
            Icon(Icons.schedule, color: color),
            const SizedBox(width: 8),
            Expanded(
              child: Text(
                '${row['tenor_days']} days',
                style: const TextStyle(
                  fontSize: 21,
                  fontWeight: FontWeight.w800,
                ),
              ),
            ),
            Text(
              '${row['currency']}',
              style: const TextStyle(fontWeight: FontWeight.w700),
            ),
          ],
        ),
        const SizedBox(height: 24),
        Text(
          _rate(row['stop_rate']),
          style: TextStyle(
            fontSize: 36,
            fontWeight: FontWeight.w800,
            color: color,
          ),
        ),
        const Text('Stop rate'),
        const SizedBox(height: 24),
        _Fact('Maturity', _date(row['maturity_date'])),
        _Fact('Settlement', _date(row['settlement_date'])),
        _Fact('Subscription', _rate(row['subscription_rate'])),
        _Fact(
          'Bid rate range',
          '${_rate(row['low_rate'])} – ${_rate(row['high_rate'])}',
        ),
      ],
    );
  }
}

class _BondCard extends StatelessWidget {
  const _BondCard({required this.row});
  final Map<String, dynamic> row;
  @override
  Widget build(BuildContext context) {
    final category = bondCategory(row);
    final color = _ink(
      context,
      category == 'Eurobonds'
          ? _blue
          : category == 'Sukuk'
          ? _amber
          : _emerald,
    );
    return _InstrumentCard(
      color: color,
      children: [
        Row(
          children: [
            Icon(Icons.account_balance_outlined, color: color),
            const SizedBox(width: 8),
            Expanded(
              child: Text(
                category,
                style: TextStyle(color: color, fontWeight: FontWeight.w700),
              ),
            ),
            Text('${row['currency']}'),
          ],
        ),
        const SizedBox(height: 16),
        Text(
          '${row['name']}',
          style: const TextStyle(fontSize: 20, fontWeight: FontWeight.w800),
        ),
        const SizedBox(height: 6),
        Text('${row['ticker']}', style: Theme.of(context).textTheme.bodySmall),
        const SizedBox(height: 20),
        Text(
          _rate(row['coupon_rate']),
          style: TextStyle(
            fontSize: 30,
            color: color,
            fontWeight: FontWeight.w800,
          ),
        ),
        Text(
          category == 'Sukuk' ? 'Rental rate (provider coupon)' : 'Coupon rate',
        ),
        const SizedBox(height: 20),
        _Fact('Yield to maturity', _rate(row['yield_to_maturity'])),
        _Fact(
          'Clean price',
          _number(row['clean_price'])?.toStringAsFixed(2) ?? 'Not available',
        ),
        _Fact('Maturity', _date(row['maturity_date'])),
        _Fact('Quote date', _date(row['latest_quote_date'])),
        const SizedBox(height: 12),
        TextButton.icon(
          onPressed: () => showDialog<void>(
            context: context,
            builder: (_) => _BondDetail(row: row),
          ),
          icon: const Icon(Icons.arrow_forward),
          label: const Text('Bond details'),
        ),
      ],
    );
  }
}

class _InstrumentCard extends StatelessWidget {
  const _InstrumentCard({required this.color, required this.children});
  final Color color;
  final List<Widget> children;
  @override
  Widget build(BuildContext context) => Container(
    padding: const EdgeInsets.all(20),
    decoration: BoxDecoration(
      color: Theme.of(context).colorScheme.surface,
      borderRadius: BorderRadius.circular(8),
      border: Border(top: BorderSide(color: color, width: 4)),
    ),
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: children,
    ),
  );
}

class _Fact extends StatelessWidget {
  const _Fact(this.label, this.value);
  final String label, value;
  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.symmetric(vertical: 7),
    child: Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Expanded(
          child: Text(label, style: Theme.of(context).textTheme.bodySmall),
        ),
        const SizedBox(width: 12),
        Flexible(
          child: Text(
            value,
            textAlign: TextAlign.end,
            style: const TextStyle(fontWeight: FontWeight.w600),
          ),
        ),
      ],
    ),
  );
}

class _BondDetail extends StatelessWidget {
  const _BondDetail({required this.row});
  final Map<String, dynamic> row;
  @override
  Widget build(BuildContext context) {
    final uri = Uri.tryParse('${row['source_url']}');
    final safeSource =
        uri != null &&
        uri.scheme == 'https' &&
        (uri.host == 'ngxgroup.com' || uri.host.endsWith('.ngxgroup.com'));
    return AlertDialog(
      title: Text('${row['name']}'),
      content: SizedBox(
        width: 440,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              _Fact('Issuer', '${row['issuer']}'),
              _Fact('Ticker', '${row['ticker']}'),
              _Fact(
                'Exchange',
                '${row['listing_exchange'] ?? 'Not available'}',
              ),
              _Fact('Currency', '${row['currency']}'),
              _Fact('Coupon rate', _rate(row['coupon_rate'])),
              _Fact('Yield to maturity', _rate(row['yield_to_maturity'])),
              _Fact('Maturity', _date(row['maturity_date'])),
              _Fact('Quote date', _date(row['latest_quote_date'])),
            ],
          ),
        ),
      ),
      actions: [
        if (safeSource)
          TextButton.icon(
            icon: const Icon(Icons.open_in_new),
            label: const Text('NGX source'),
            onPressed: () async {
              try {
                if (!await launchUrl(
                  uri,
                  mode: LaunchMode.externalApplication,
                )) {
                  throw Exception();
                }
              } catch (_) {
                if (context.mounted) {
                  ScaffoldMessenger.of(context).showSnackBar(
                    const SnackBar(
                      content: Text('Could not open the NGX source.'),
                    ),
                  );
                }
              }
            },
          ),
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('Close'),
        ),
      ],
    );
  }
}
