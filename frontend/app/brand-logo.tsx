type BrandLogoProps = {
  tone?: 'light' | 'dark';
  width?: number | string;
  className?: string;
};

export function BrandLogo({tone = 'light', width = 145, className = ''}: BrandLogoProps) {
  return (
    <svg className={`aitne-wordmark aitne-wordmark--${tone} ${className}`.trim()}
      style={{width}} viewBox="0 0 226 76" aria-hidden="true" focusable="false">
      <g fill="none" stroke="currentColor" strokeWidth="12" strokeLinecap="round" strokeLinejoin="round">
        <circle cx="26" cy="45" r="19"/>
        <path d="M45 26v38 M66 26v38 M82 26h25 M92 12v39q0 15 16 12"/>
        <path d="M125 64V26m0 17c0-22 35-25 35 0v21"/>
        <path d="M179 44h39c-1-24-38-25-39 1-1 19 21 24 34 15"/>
      </g>
      <circle className="aitne-dot" cx="66" cy="10" r="7" fill="currentColor"/>
    </svg>
  );
}
