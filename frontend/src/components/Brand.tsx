import { type ReactNode, useState } from "react";

/** The company's logo files, served from public/brand/ on this installation only (that folder
 *  is gitignored, so the public code carries no company branding). Missing files fall back to
 *  the generic "E" mark / no logo. */
export const BRAND = {
  mark: "/brand/mark.png", // square emblem: sidebar, sign-in card
  logo: "/brand/logo.png", // full logo: sign-in page
  icon: "/brand/favicon.png", // browser tab
};

/** The emblem in a tile (28px in the sidebar), else `fallback` (the generic "E"). */
export function BrandMark({ className = "brand-mark", fallback }: {
  className?: string; fallback?: ReactNode;
}) {
  const [failed, setFailed] = useState(false);
  if (failed) return <>{fallback ?? <div className={className}>E</div>}</>;
  return (
    <div className={`${className} brand-mark-img`}>
      <img src={BRAND.mark} alt="" onError={() => setFailed(true)} />
    </div>
  );
}

/** The full company logo (then `after`), or `fallback` when this installation has none. */
export function BrandLogo({ className = "", fallback = null, after = null }: {
  className?: string; fallback?: ReactNode; after?: ReactNode;
}) {
  const [failed, setFailed] = useState(false);
  if (failed) return <>{fallback}</>;
  return (
    <>
      <div className={className}>
        <img src={BRAND.logo} alt="Company logo" onError={() => setFailed(true)} />
      </div>
      {after}
    </>
  );
}

/** The emblem as a large decorative background (sign-in panel); nothing when absent. */
export function BrandWatermark({ className = "" }: { className?: string }) {
  const [failed, setFailed] = useState(false);
  if (failed) return null;
  return <img className={className} src={BRAND.mark} alt="" aria-hidden
    onError={() => setFailed(true)} />;
}

/** Use the company icon in the browser tab when this installation has one (call once). */
export function applyBrandIcon(): void {
  if (typeof document === "undefined" || document.querySelector("link[data-brand-icon]")) return;
  const probe = new Image();
  probe.onload = () => {
    const link = document.createElement("link");
    link.rel = "icon";
    link.type = "image/png";
    link.href = BRAND.icon;
    link.dataset.brandIcon = "1";
    document.querySelectorAll("link[rel='icon']").forEach((l) => l.remove());
    document.head.appendChild(link);
  };
  probe.src = BRAND.icon;
}
