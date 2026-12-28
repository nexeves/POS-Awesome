// The print format an invoice is printed with. One made from an app order uses
// the format picked in Ecommerce Order Settings, which carries the customer's
// address; everything else, or a blank setting, uses the POS Profile's own.
export default function invoice_print_format(
  pos_profile,
  ecommerce_print_format,
  is_ecommerce_order
) {
  if (is_ecommerce_order && ecommerce_print_format) {
    return ecommerce_print_format;
  }
  return pos_profile.print_format_for_online || pos_profile.print_format;
}
