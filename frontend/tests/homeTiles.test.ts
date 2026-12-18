import test from 'node:test';
import assert from 'node:assert/strict';
import {homeTiles, type HomeTileValues} from '../src/lib/homeTiles.ts';

const values: HomeTileValues = {
  invoices: '20.638',
  suppliers: '1.162',
  products: '500',
  reviews: '42',
  avg: '8,50',
  best: '305',
  worst: '112',
};

test('home fatture: 4 KPI con etichette, valori e destinazioni invariati', () => {
  const tiles = homeTiles('invoices', values);
  assert.equal(tiles.length, 4);
  assert.deepEqual(tiles.map(t => t.label), ['Fatture', 'Fornitori', 'Prodotti', 'Utenti']);
  assert.deepEqual(tiles.map(t => t.hint), ['archivio centrale', 'in anagrafica', 'nel catalogo', 'profili e PIN']);
  assert.deepEqual(tiles.map(t => t.value), ['20.638', '1.162', '500', '']);
  assert.deepEqual(tiles.map(t => t.page), ['invoices', 'suppliers', 'products', 'users']);
  assert.ok(tiles.every(t => t.reviewView === undefined));
});

test('home recensioni: 4 KPI con etichette, valori e viste invariati', () => {
  const tiles = homeTiles('reviews', values);
  assert.equal(tiles.length, 4);
  assert.deepEqual(tiles.map(t => t.label), ['Recensioni', 'Voto medio', 'Camera top', 'Da migliorare']);
  assert.deepEqual(tiles.map(t => t.hint), ['valide', 'su 10', 'ranking', 'camera critica']);
  assert.deepEqual(tiles.map(t => t.value), ['42', '8,50', '305', '112']);
  assert.deepEqual(tiles.map(t => t.reviewView), ['reviews', 'overview', 'ranking', 'ranking']);
  assert.ok(tiles.every(t => t.page === undefined));
});

test('home: griglia uniforme, nessuna forma decorativa, accenti e icone coerenti', () => {
  for (const area of ['invoices', 'reviews'] as const) {
    const tiles = homeTiles(area, values);
    assert.equal(new Set(tiles.map(t => t.key)).size, 4, 'chiavi univoche');
    assert.deepEqual(tiles.map(t => t.accent), ['teal', 'orange', 'navy', 'gold']);
    assert.equal(new Set(tiles.map(t => t.icon)).size, 4, 'un’icona per KPI');
    for (const tile of tiles) {
      assert.ok(!('shape' in tile), 'nessuna forma blob/shape per card');
      assert.ok(tile.label.length > 0 && tile.hint.length > 0);
    }
  }
});
