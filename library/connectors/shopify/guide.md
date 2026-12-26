# Shopify

### Shopify MCP

Wire config: `library/connectors/shopify/connector.yaml` (uses `${SHOPIFY_ACCESS_TOKEN}`, `${SHOPIFY_STORE_DOMAIN}`).

#### Common Ops

- **Orders:** list, search (auto-allowed reads); fulfill, refund (prompted writes)
- **Products:** create, update, manage variants, set pricing
- **Customers:** lookup by email/name, order history
- **Collections:** smart (rule-based) and manual collections

#### Permissions

Read-only tools (`get*`, `list*`) are auto-allowed for every bot that attaches this MCP, so headless bots never stall on a read prompt. Mutations (`createProduct`, `updateProduct`, `createRefund`, `adjustInventory`, etc.) always prompt; a bot that genuinely needs an unattended write gets it via fleet.yaml `tool_permissions.allow`. Split declared in `library/connectors/shopify/connector.yaml` `server.tools` (see `library/connectors/README.md`).

#### Hidden / Unlisted Product Pattern

To make a product unlisted (buyable via direct link but not browsable in collections):

1. Set product type to `"Hidden"`
2. Add the tag `"hidden"`

This drops the product from smart collections that match on product type. Add an explicit rule to key collections: `TAG NOT_EQUALS hidden`.

The product remains accessible at `store.com/products/[handle]` and stays in any manual collections. Used for exclusive drops shared via direct link only.

#### Sales Channel Routing

When running a headless storefront alongside Shopify's native storefront, products must be published to the correct sales channel to appear. A custom sales channel (e.g., "API Store Manager") controls what the headless site shows independently of the Shopify Online Store channel.

#### Gotchas

- Shopify webhooks can't point to the store's own domain — use the deployment URL (e.g., `project.vercel.app/api/revalidate`) for revalidation hooks
- Printify fulfillment status doesn't always sync back to Shopify — monitor for orphaned unfulfilled orders
- Discount codes and inventory adjustments have audit-trail implications — flag the human before creating or modifying
