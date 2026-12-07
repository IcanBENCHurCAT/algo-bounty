import BountyDetailClient from './BountyDetailClient'

export function generateStaticParams() {
  return [{ bounty_id: '_' }]
}

export default function BountyDetailPage() {
  return <BountyDetailClient />
}
