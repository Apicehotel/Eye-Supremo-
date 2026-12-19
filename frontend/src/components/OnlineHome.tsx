import {useEffect, useState} from 'react';
import {Building2, FileText, MessageSquareText, Package, Star, TrendingDown, Trophy, Users} from 'lucide-react';
import {api, euro, eyeApi} from '../lib/api';
import {normalizedReviewRating} from '../lib/reviewRating';
import {homeTiles, type HomeIconName} from '../lib/homeTiles';
import {entryTypeFilterSummary, hotelSpendRanking, topProductsByPurchases, type EntryTypeFilterLike, type HotelSpendSummary, type TopProduct} from '../lib/homeRankings';
import type {Page} from './Shell';

type Listing = {total?: number; count?: number; items?: unknown[]};
type CatalogPage = {central_total?: number | null; items?: {nome_canonico?: unknown; purchases?: unknown}[]};
type TopPurchasesPage = {items?: {nome_canonico?: unknown; purchases?: unknown}[]; total?: number | null; ranked?: number | null; entry_type_filter?: EntryTypeFilterLike | null};
type TopState =
  | {status: 'ready'; products: TopProduct[]; catalogTotal: number | null; ranked: number | null; entryTypeSummary: string | null}
  | {status: 'unavailable'};
type InvoicePage = {total?: number; items?: {total?: unknown; destination_hotel?: unknown}[]};
// Tetto dichiarato della scansione fatture per la spesa per hotel: pagine
// gateway da 500 fino a copertura del totale dichiarato (oggi 20.638).
const HOTEL_SPEND_SCAN_CAP = 25000;
const HOTEL_SPEND_PAGE = 500;
type Rev = {rating: number | null; source: string | null};

const fmt = (n: number | null | undefined) => (n === null || n === undefined ? '–' : n.toLocaleString('it-IT'));

const ICONS: Record<HomeIconName, typeof FileText> = {
  invoices: FileText,
  suppliers: Building2,
  products: Package,
  users: Users,
  reviews: MessageSquareText,
  average: Star,
  best: Trophy,
  worst: TrendingDown,
};

export function OnlineHome({area, go, openReviews}: {area: 'invoices' | 'reviews'; go: (p: Page) => void; openReviews: (view: string) => void}) {
  const [data, setData] = useState<{invoices: number | null; suppliers: number | null; products: number | null; reviews: number | null; avg: number | null; rooms: number | null; best: string; worst: string}>({invoices: null, suppliers: null, products: null, reviews: null, avg: null, rooms: null, best: '–', worst: '–'});
  const [top, setTop] = useState<TopState | null>(null);
  const [hotels, setHotels] = useState<{summary: HotelSpendSummary; scanned: number; declaredTotal: number | null; complete: boolean} | null>(null);
  useEffect(() => {
    let alive = true;
    const patch = (p: Partial<typeof data>) => alive && setData(d => ({...d, ...p}));
    if (area === 'invoices') {
      eyeApi<Listing>('/central/invoices?limit=1').then(r => patch({invoices: r.total ?? r.count ?? null})).catch(() => {});
      eyeApi<Listing>('/central/suppliers').then(r => patch({suppliers: r.count ?? r.total ?? r.items?.length ?? null})).catch(() => {});
      // Il conteggio prodotti vive nell'area "core": con eyeApi la rotta
      // /products online non esiste (404 nascosto dal catch) e la card
      // restava a "–". api() raggiunge la RPC catalogo; il totale vero e'
      // central_total (meta=1), non la lunghezza della pagina scaricata.
      api<CatalogPage>('/products?limit=1&meta=1')
        .then(r => patch({products: typeof r?.central_total === 'number' ? r.central_total : Array.isArray(r?.items) ? r.items.length : null}))
        .catch(() => {});
      // Top 5 prodotti: classifica completa dalla RPC centrale dedicata
      // (ordinamento per acquisti sull'intero catalogo, lato server).
      // Se la RPC non e' ancora applicata sul centrale la sezione lo
      // dichiara: mai una classifica parziale presentata come completa.
      api<TopPurchasesPage>('/products/top-purchases?limit=5')
        .then(r => {
          const items = Array.isArray(r?.items) ? r.items : [];
          if (alive) setTop({status: 'ready', products: topProductsByPurchases(items, 5), catalogTotal: typeof r?.total === 'number' ? r.total : null, ranked: typeof r?.ranked === 'number' ? r.ranked : null, entryTypeSummary: entryTypeFilterSummary(r?.entry_type_filter)});
        })
        .catch(() => { if (alive) setTop({status: 'unavailable'}); });
      // Spesa per hotel: pagine gateway complete fino al totale dichiarato
      // (tetto dichiarato HOTEL_SPEND_SCAN_CAP), aggregate nel browser.
      (async () => {
        try {
          const all: NonNullable<InvoicePage['items']> = [];
          let declaredTotal: number | null = null;
          for (let offset = 0; offset < HOTEL_SPEND_SCAN_CAP; offset += HOTEL_SPEND_PAGE) {
            const page = await eyeApi<InvoicePage>(`/central/invoices?limit=${HOTEL_SPEND_PAGE}&offset=${offset}`);
            const items = Array.isArray(page?.items) ? page.items : [];
            if (typeof page?.total === 'number') declaredTotal = page.total;
            all.push(...items);
            if (!items.length || (declaredTotal !== null && all.length >= declaredTotal)) break;
          }
          if (alive) setHotels({summary: hotelSpendRanking(all), scanned: all.length, declaredTotal, complete: declaredTotal !== null && all.length >= declaredTotal});
        } catch { if (alive) setHotels(null); }
      })();
    } else {
      eyeApi<Rev[]>('/reviews').then(r => {
        const votes = r.map(x => normalizedReviewRating(x)).filter((x): x is number => x !== null);
        patch({reviews: r.length, avg: votes.length ? votes.reduce((a, b) => a + b, 0) / votes.length : null});
      }).catch(() => {});
      eyeApi<{best_rooms: {room: string}[]; worst_rooms: {room: string}[]}>('/rankings?limit=1').then(r => patch({best: r.best_rooms?.[0]?.room ?? '–', worst: r.worst_rooms?.[0]?.room ?? '–'})).catch(() => {});
      eyeApi<{rooms: unknown[]}>('/rankings/timeline').then(r => patch({rooms: r.rooms.length})).catch(() => {});
    }
    return () => {alive = false;};
  }, [area]);
  const tiles = homeTiles(area, {
    invoices: fmt(data.invoices),
    suppliers: fmt(data.suppliers),
    products: fmt(data.products),
    reviews: fmt(data.reviews),
    avg: data.avg === null ? '–' : data.avg.toFixed(2).replace('.', ','),
    best: data.best,
    worst: data.worst,
  });
  const title = area === 'invoices' ? 'Panoramica fatture' : 'Panoramica recensioni';
  const subtitle = area === 'invoices' ? 'I numeri chiave dell’archivio centrale' : 'I numeri chiave delle recensioni';
  return <section className="home" aria-label={area === 'invoices' ? 'Home fatture' : 'Home recensioni'}>
    <header className="home-head">
      <h2>{title}</h2>
      <p>{subtitle}</p>
    </header>
    <div className="home-grid">
      {tiles.map(t => {
        const Icon = ICONS[t.icon];
        return <button key={t.key} className={`home-tile accent-${t.accent}`} onClick={() => (t.page ? go(t.page as Page) : openReviews(t.reviewView ?? 'reviews'))}>
          <span className="home-tile-top">
            <span className="home-tile-icon"><Icon size={19} strokeWidth={2} /></span>
            <small>{t.label}</small>
          </span>
          <strong>{t.value || '→'}</strong>
          <em>{t.hint}</em>
        </button>;
      })}
    </div>
    {area === 'invoices' && <>
      <section className="home-section" aria-label="Prodotti più comprati">
        <header className="home-section-head">
          <h3>Prodotti più comprati</h3>
          <p>Top 5 per numero di acquisti (righe in fattura) su tutto il catalogo centrale{top?.status === 'ready' && top.ranked !== null ? <>: {fmt(top.ranked)} prodotti con almeno un acquisto{top.catalogTotal !== null ? <> su {fmt(top.catalogTotal)} del catalogo</> : null}</> : ''}.</p>
        </header>
        {top === null ? <p className="home-section-note">Caricamento…</p>
          : top.status === 'unavailable' ? <p className="home-section-note">La classifica completa non è ancora attiva sul centrale: verrà mostrata appena la nuova funzione centrale sarà applicata. Nessuna classifica parziale viene presentata come completa.</p>
          : top.products.length === 0 ? <p className="home-section-note">Nessun dato di acquisto disponibile nella versione online.</p>
          : <>{top.entryTypeSummary ? <p className="home-section-note">{top.entryTypeSummary}</p> : null}
            <ol className="home-rank">
              {top.products.map((p, i) => <li key={p.name}>
                <button type="button" className="home-rank-row" onClick={() => go('products')}>
                  <span className="home-rank-pos">{i + 1}</span>
                  <span className="home-rank-name">{p.name}</span>
                  <strong>{fmt(p.purchases)} acquisti</strong>
                </button>
              </li>)}
            </ol></>}
      </section>
      <section className="home-section" aria-label="Spesa per hotel">
        <header className="home-section-head">
          <h3>Hotel che ha speso di più</h3>
          <p>Spesa dalle fatture centrali, raggruppata per la destinazione riportata su ogni fattura{hotels && !hotels.complete ? <> — calcolo sulle prime {fmt(hotels.scanned)} fatture su {fmt(hotels.declaredTotal)}</> : ''}.</p>
        </header>
        {hotels === null ? <p className="home-section-note">Caricamento…</p>
          : hotels.summary.ranking.length === 0 ? <p className="home-section-note">
              Nessuna fattura centrale riporta la destinazione: <strong>{fmt(hotels.summary.unassigned.invoices)} fatture</strong> senza
              destinazione, <strong>{euro(hotels.summary.unassigned.spend)}</strong> non attribuiti a nessun hotel.
              La destinazione si assegna nell’app locale: le fatture già sul centrale la riceveranno alla prossima sincronizzazione dai PC.
            </p>
          : <>
              <ol className="home-rank">
                {hotels.summary.ranking.map((h, i) => <li key={h.code ?? h.label}>
                  <div className="home-rank-row static">
                    <span className="home-rank-pos">{i + 1}</span>
                    <span className="home-rank-name">{h.label}<small>{fmt(h.invoices)} fatture</small></span>
                    <strong>{euro(h.spend)}</strong>
                  </div>
                </li>)}
              </ol>
              {hotels.summary.unassigned.invoices > 0 && <p className="home-section-note">
                Altre {fmt(hotels.summary.unassigned.invoices)} fatture senza destinazione ({euro(hotels.summary.unassigned.spend)}) non sono attribuite a nessun hotel.
              </p>}
            </>}
      </section>
    </>}
  </section>;
}
