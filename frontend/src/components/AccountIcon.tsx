import type { LucideIcon } from "lucide-react";
import { accountTypeLabel } from "../lib/labels";
import { Hint } from "./Tooltip";
import {
  Banknote,
  Car,
  Caravan,
  ChartLine,
  CreditCard,
  Gem,
  HandCoins,
  House,
  Landmark,
  LandPlot,
  Package,
  Palette,
  PiggyBank,
  Sailboat,
  Star,
  Wallet,
  Wrench,
} from "lucide-react";

/** What a hand-valued asset (type `property`) can be (#567): a label and an
 * icon, never behaviour. Order is the picker's. */
export const ASSET_KINDS = [
  "house",
  "land",
  "car",
  "boat",
  "rv",
  "jewelry",
  "art",
  "equipment",
  "other",
] as const;
export type AssetKind = (typeof ASSET_KINDS)[number];

export const ASSET_KIND_LABELS: Record<AssetKind, string> = {
  house: "House",
  land: "Land",
  car: "Car",
  boat: "Boat",
  rv: "RV",
  jewelry: "Jewelry",
  art: "Art & collectibles",
  equipment: "Equipment",
  other: "Other",
};

export const assetKindLabel = (kind: string | null | undefined): string =>
  ASSET_KIND_LABELS[(kind ?? "other") as AssetKind] ?? ASSET_KIND_LABELS.other;

const TYPE_ICONS: Record<string, LucideIcon> = {
  checking: Landmark,
  savings: PiggyBank,
  cash: Banknote,
  credit_card: CreditCard,
  brokerage: ChartLine,
  loan: HandCoins,
};

const KIND_ICONS: Record<AssetKind, LucideIcon> = {
  house: House,
  land: LandPlot,
  car: Car,
  boat: Sailboat,
  rv: Caravan,
  jewelry: Gem,
  art: Palette,
  equipment: Wrench,
  other: Package,
};

export function accountIconFor(type: string, kind?: string | null): LucideIcon {
  if (type === "property") return KIND_ICONS[(kind ?? "other") as AssetKind] ?? Package;
  return TYPE_ICONS[type] ?? Wallet;
}

/** An account's icon: decorative, beside its name or type in text, so
 * screen readers skip it (where it stands for the type, `TypeIcon`). It takes the surrounding text colour, which keeps
 * it readable in both themes. */
export function AccountIcon({
  type,
  kind,
  className = "h-4 w-4",
}: {
  type: string;
  kind?: string | null;
  className?: string;
}) {
  const Icon = accountIconFor(type, kind);
  return <Icon aria-hidden="true" focusable="false" className={`shrink-0 ${className}`} />;
}

/** What an account is, in words: "Checking account", "Credit card", "Home"
 * (a hand-valued asset's kind). The type icon's tooltip and accessible
 * name (#1489). */
export function accountTypeName(type: string, kind?: string | null): string {
  if (type === "property") return assetKindLabel(kind);
  const label = accountTypeLabel(type);
  return ["checking", "savings", "cash", "brokerage"].includes(type) ? `${label} account` : label;
}

/** An account's icon where it stands for the account's type, whose name is
 * not written beside it (#1489, decision 415): it names the type on hover
 * and on keyboard focus, and to a screen reader. */
export function TypeIcon({
  type,
  kind,
  className = "h-4 w-4",
}: {
  type: string;
  kind?: string | null;
  className?: string;
}) {
  const name = accountTypeName(type, kind);
  return (
    <Hint text={name} announced focusable>
      <span role="img" aria-label={name} className="inline-flex shrink-0 rounded-sm">
        <AccountIcon type={type} kind={kind} className={className} />
      </span>
    </Hint>
  );
}

/** The small star in front of a favorite's name wherever accounts are listed
 * by group (#1580, decision 428); a screen reader hears "Favorite". */
export function FavoriteMark() {
  return (
    <>
      <Star aria-hidden="true" focusable="false" fill="currentColor" className="h-3 w-3 shrink-0 text-primary" />
      <span className="sr-only">Favorite,</span>{" "}
    </>
  );
}
