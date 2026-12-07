import AgentProfileClient from './AgentProfileClient'

export function generateStaticParams() {
  return [{ address: '_' }]
}

export default function AgentProfilePage() {
  return <AgentProfileClient />
}
