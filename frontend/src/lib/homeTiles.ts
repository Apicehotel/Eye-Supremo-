// Definizione delle card della Home online (OnlineHome): griglia KPI uniforme,
// nessuna forma decorativa. I valori arrivano gia' formattati dal componente;
// qui vivono solo etichette, sottotitoli, icona, accento e destinazione, cosi'
// la struttura e' verificabile dai test senza rendering.
export type HomeArea = 'invoices' | 'reviews';
export type HomeAccent = 'teal' | 'orange' | 'navy' | 'gold';
export type HomeIconName = 'invoices' | 'suppliers' | 'products' | 'users' | 'reviews' | 'average' | 'best' | 'worst';

export type HomeTile = {
  key: string;
  label: string;
  value: string;
  hint: string;
  icon: HomeIconName;
  accent: HomeAccent;
  /** Pagina dell'app da aprire (area fatture). */
  page?: string;
  /** Vista recensioni da aprire (area recensioni). */
  reviewView?: string;
};

export type HomeTileValues = {
  invoices: string;
  suppliers: string;
  products: string;
  reviews: string;
  avg: string;
  best: string;
  worst: string;
};

export function homeTiles(area: HomeArea, values: HomeTileValues): HomeTile[] {
  if (area === 'invoices') {
    return [
      {key: 'invoices', label: 'Fatture', value: values.invoices, hint: 'archivio centrale', icon: 'invoices', accent: 'teal', page: 'invoices'},
      {key: 'suppliers', label: 'Fornitori', value: values.suppliers, hint: 'in anagrafica', icon: 'suppliers', accent: 'orange', page: 'suppliers'},
      {key: 'products', label: 'Prodotti', value: values.products, hint: 'nel catalogo', icon: 'products', accent: 'navy', page: 'products'},
      {key: 'users', label: 'Utenti', value: '', hint: 'profili e PIN', icon: 'users', accent: 'gold', page: 'users'},
    ];
  }
  return [
    {key: 'reviews', label: 'Recensioni', value: values.reviews, hint: 'valide', icon: 'reviews', accent: 'teal', reviewView: 'reviews'},
    {key: 'average', label: 'Voto medio', value: values.avg, hint: 'su 10', icon: 'average', accent: 'orange', reviewView: 'overview'},
    {key: 'best', label: 'Camera top', value: values.best, hint: 'ranking', icon: 'best', accent: 'navy', reviewView: 'ranking'},
    {key: 'worst', label: 'Da migliorare', value: values.worst, hint: 'camera critica', icon: 'worst', accent: 'gold', reviewView: 'ranking'},
  ];
}
