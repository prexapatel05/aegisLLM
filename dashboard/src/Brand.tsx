/** The mark: a shield with one path going in and two coming out (failover). */
export function Mark({ size = 26 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className="mark">
      <path
        className="mark-shield"
        d="M16 2.5 27.5 6v9.2c0 7-4.7 12-11.5 14.3C9.2 27.2 4.5 22.2 4.5 15.2V6Z"
      />
      <path className="mark-path" d="M9 15.5h5.5l3.5-4.5h5M14.5 15.5 18 20h5" />
    </svg>
  );
}

export function Brand({ href }: { href: string }) {
  return (
    <a className="brand" href={href}>
      <Mark />
      AegisLLM
    </a>
  );
}
