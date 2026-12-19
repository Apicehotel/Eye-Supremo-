import test from 'node:test';
import assert from 'node:assert/strict';
import {process, rankings, type ReviewPayload} from '../src/lib/reviewsEngine.ts';
import {isPlausibleRoomCode} from '../src/lib/roomAverages.ts';

const payload = (over: Partial<ReviewPayload>): ReviewPayload => ({
  id: 'x', hotel: 'Hotel Giò', hotel_code: 'gio', room: '201', author: null, source: 'Booking',
  rating: null, date: '2026-01-01', text: 'testo inventato', scores: {}, tags: [],
  normalized_key: 'k', valid: true, excluded_reason: null, raw_review_id: 0, origin: 'supabase',
  ...over,
});

test('ranking camere: voti misti Booking /10 e Google /5 normalizzati sulla stessa scala', () => {
  // Booking 8/10 + Google 5/5 (=10/10) sulla stessa camera: media normalizzata 9/10.
  // Con la media grezza sarebbe 6,5: le scale non si mescolano più.
  const rank = rankings([
    payload({room: '201', source: 'Booking', rating: 8}),
    payload({room: '201', source: 'Google', rating: 5}),
  ]);
  assert.equal(rank.best_rooms.length, 1);
  assert.equal(rank.best_rooms[0].rating, 9);
  assert.equal(rank.best_rooms[0].score, 6.12); // 9 × (0,6 + 0,4 × 2/10)
  assert.equal(rank.best_rooms[0].reviews, 2);
});

test('ranking camere: una camera senza voti non è «0/10» e resta fuori dal ranking', () => {
  const rank = rankings([
    payload({room: '202', source: 'Booking', rating: null}),
    payload({room: '202', source: 'Google', rating: null}),
    payload({room: '201', source: 'Booking', rating: 7}),
  ]);
  assert.deepEqual(rank.best_rooms.map(r => r.room), ['201']);
  assert.deepEqual(rank.worst_rooms.map(r => r.room), ['201']);
});

test('criterio unico codice camera: 3–4 cifre (lettera finale ok), il resto è senza camera', () => {
  assert.equal(isPlausibleRoomCode('201'), true);
  assert.equal(isPlausibleRoomCode('1108A'), true);
  assert.equal(isPlausibleRoomCode('10'), false);
  assert.equal(isPlausibleRoomCode('12'), false);
  assert.equal(isPlausibleRoomCode('pulita'), false);
  assert.equal(isPlausibleRoomCode(''), false);
  const processed = process([
    {sync_uuid: 'a', hotel_code: 'gio', review_date: '2026-01-01', source: 'Booking', author: null, rating: 8, room_code: '10', text: 'Camera inventata bella e pulita'},
    {sync_uuid: 'b', hotel_code: 'gio', review_date: '2026-01-02', source: 'Booking', author: null, rating: 8, room_code: 'pulita', text: 'Camera inventata bella e pulita'},
    {sync_uuid: 'c', hotel_code: 'gio', review_date: '2026-01-03', source: 'Booking', author: null, rating: 8, room_code: '201', text: 'Camera inventata bella e pulita'},
  ]);
  assert.equal(processed.valid.filter(r => r.room === '201').length, 1);
  assert.equal(processed.valid.filter(r => r.room === null).length, 2);
});

test('duplicati stretti deduplicati nelle statistiche (comportamento invariato)', () => {
  const base = {hotel_code: 'gio', review_date: '2026-01-01', source: 'Booking', author: null, rating: 8, room_code: '201', text: 'Camera inventata bella e pulita'};
  const processed = process([
    {sync_uuid: 'uno', ...base},
    {sync_uuid: 'due', ...base},
  ]);
  assert.equal(processed.valid.length, 1);
  assert.equal(processed.stats.duplicates, 1);
});
