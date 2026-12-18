import {useEffect, useState} from 'react';
import {Building2, FileText, MessageSquareText, Package, Star, TrendingDown, Trophy, Users} from 'lucide-react';
import {eyeApi} from '../lib/api';
import {normalizedReviewRating} from '../lib/reviewRating';
import {homeTiles, type HomeIconName} from '../lib/homeTiles';
import type {Page} from './Shell';

type Listing = {total?: number; count?: number; items?: unknown[]};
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
  useEffect(() => {
    let alive = true;
    const patch = (p: Partial<typeof data>) => alive && setData(d => ({...d, ...p}));
    if (area === 'invoices') {
      eyeApi<Listing>('/central/invoices?limit=1').then(r => patch({invoices: r.total ?? r.count ?? null})).catch(() => {});
      eyeApi<Listing>('/central/suppliers').then(r => patch({suppliers: r.count ?? r.total ?? r.items?.length ?? null})).catch(() => {});
      eyeApi<unknown[]>('/products?limit=500').then(r => patch({products: r.length})).catch(() => {});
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
  </section>;
}
