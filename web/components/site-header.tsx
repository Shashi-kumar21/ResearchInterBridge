import Link from "next/link";

/**
 * Shared header. A server component: the account forms are the only client code
 * on the site, so navigation stays out of the browser bundle.
 */
export function SiteHeader() {
  return (
    <header className="site-header">
      <Link className="brand" href="/">
        ResearchInterBridge
      </Link>
      <span className="phase">Phase 6 · no email can be sent yet</span>
      <nav className="site-nav" aria-label="Account">
        <Link href="/onboarding">Profile</Link>
        <Link href="/documents">Documents</Link>
        <Link href="/facts">Facts</Link>
        <Link href="/research">Research</Link>
        <Link href="/matches">Matches</Link>
        <Link href="/cv">CV</Link>
        <Link href="/drafts">Drafts</Link>
        <Link href="/accounts">Accounts</Link>
        <Link href="/consent">Consent</Link>
        <Link href="/login">Sign in</Link>
        <Link href="/register">Create account</Link>
      </nav>
    </header>
  );
}
