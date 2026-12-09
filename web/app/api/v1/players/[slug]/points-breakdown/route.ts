import { error, ok } from '@/lib/server/api';
import { getPlayerPointsBreakdown } from '@/lib/server/points-breakdown';

export async function GET(
  request: Request,
  { params }: { params: Promise<{ slug: string }> },
) {
  const { slug } = await params;
  const { searchParams } = new URL(request.url);
  const category = searchParams.get('category') ?? 'women_singles';
  const rawSnapshotId = searchParams.get('snapshot_id');

  let snapshotId: number | undefined;
  if (rawSnapshotId !== null && rawSnapshotId.trim() !== '') {
    const parsed = Number(rawSnapshotId);
    if (!Number.isInteger(parsed) || parsed <= 0) {
      return error(400, 40001, 'Invalid snapshot_id');
    }
    snapshotId = parsed;
  }

  const data = getPlayerPointsBreakdown(slug, { category, snapshotId });
  if (!data) {
    return error(404, 40401, 'Player not found');
  }

  return ok(data);
}
