<template>
  <v-row justify="center">
    <v-dialog v-model="dialog" max-width="1100px" scrollable>
      <v-card>
        <v-card-title>
          <span class="headline primary--text">{{ __('Expense / Receipt / Bank Deposit') }}</span>
          <v-spacer></v-spacer>
          <v-btn icon @click="dialog = false">
            <v-icon>mdi-close</v-icon>
          </v-btn>
        </v-card-title>
        <v-card-subtitle v-if="options">
          {{ options.pos_profile }} &middot; {{ __('Cost Center') }}:
          <strong>{{ options.cost_center }}</strong>
        </v-card-subtitle>
        <v-divider></v-divider>

        <v-card-text v-if="options" class="pt-4">
          <v-btn-toggle v-model="entry.entry_type" mandatory class="mb-4">
            <v-btn
              v-for="(type, name) in types"
              :key="name"
              :value="name"
              :class="entry.entry_type == name ? type.color + ' white--text' : ''"
            >
              <v-icon left :color="entry.entry_type == name ? 'white' : ''">{{ type.icon }}</v-icon>
              {{ __(name) }}
            </v-btn>
          </v-btn-toggle>

          <v-row dense>
            <v-col cols="12" md="5">
              <v-autocomplete
                dense
                outlined
                clearable
                auto-select-first
                color="primary"
                :label="type.account_label"
                v-model="entry.account"
                :items="account_items"
                item-text="account_name"
                item-value="name"
                :no-data-text="__('No accounts found')"
                hide-details
              ></v-autocomplete>
            </v-col>
            <v-col cols="12" md="4">
              <v-select
                dense
                outlined
                color="primary"
                :label="type.mode_label"
                v-model="entry.mode_of_payment"
                :items="options.modes_of_payment"
                hide-details
              ></v-select>
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field
                dense
                outlined
                color="primary"
                type="number"
                min="0"
                :label="__('Amount')"
                v-model="entry.amount"
                :prefix="currencySymbol(options.currency)"
                hide-details
                @wheel.native.prevent
              ></v-text-field>
            </v-col>
            <v-col cols="12" md="3">
              <v-text-field
                dense
                outlined
                color="primary"
                type="date"
                :label="__('Date')"
                v-model="entry.posting_date"
                :max="options.today"
                :disabled="!options.allow_change_posting_date"
                hide-details
              ></v-text-field>
            </v-col>
            <v-col cols="12" md="6">
              <v-text-field
                dense
                outlined
                color="primary"
                :label="__('Remarks')"
                v-model="entry.remarks"
                hide-details
              ></v-text-field>
            </v-col>
            <v-col cols="12" md="3">
              <v-btn block color="primary" dark @click="review">{{ __('Post') }}</v-btn>
            </v-col>
          </v-row>

          <v-divider class="my-4"></v-divider>

          <v-row dense align="center">
            <v-col cols="12" md="3">
              <strong>{{ __('My Entries') }}</strong>
            </v-col>
            <v-col cols="6" md="3">
              <v-text-field
                dense
                outlined
                type="date"
                :label="__('From Date')"
                v-model="from_date"
                :max="options.today"
                hide-details
                @change="load_entries"
              ></v-text-field>
            </v-col>
            <v-col cols="6" md="3">
              <v-text-field
                dense
                outlined
                type="date"
                :label="__('To Date')"
                v-model="to_date"
                :max="options.today"
                hide-details
                @change="load_entries"
              ></v-text-field>
            </v-col>
            <v-col cols="12" md="3" class="text-end">
              <div v-for="(type, name) in types" :key="name" :class="type.color + '--text'">
                {{ __(name) }}: {{ money(total(name)) }}
              </div>
            </v-col>
          </v-row>

          <v-data-table
            :headers="headers"
            :items="entries"
            item-key="name"
            class="elevation-1 mt-2"
            :loading="loading"
            :items-per-page="10"
            :no-data-text="__('No entries for these dates')"
          >
            <template v-slot:item.posting_date="{ item }">
              {{ format_date(item.posting_date) }}
            </template>
            <template v-slot:item.entry_type="{ item }">
              <span :class="(types[item.entry_type] || {}).color + '--text'">
                {{ __(item.entry_type) }}
              </span>
            </template>
            <template v-slot:item.amount="{ item }">{{ money(item.amount) }}</template>
            <template v-slot:item.name="{ item }">
              <a :href="'/app/journal-entry/' + encodeURIComponent(item.name)" target="_blank">
                {{ item.name }}
              </a>
              <v-chip v-if="item.docstatus == 2" x-small color="error" outlined>
                {{ __('Cancelled') }}
              </v-chip>
            </template>
          </v-data-table>
        </v-card-text>
      </v-card>
    </v-dialog>

    <v-dialog v-model="confirm_dialog" max-width="440px" :persistent="saving">
      <v-card v-if="options">
        <v-card-title class="primary--text">
          {{ type.confirm_title }}
        </v-card-title>
        <v-card-text>
          <div class="text-h5 mb-3" :class="type.color + '--text'">
            {{ money(entry.amount) }}
          </div>
          <v-simple-table dense>
            <tbody>
              <tr v-for="row in summary" :key="row.label">
                <td>{{ row.label }}</td>
                <td>
                  <strong :class="{ 'warning--text': row.warn }">{{ row.value }}</strong>
                </td>
              </tr>
            </tbody>
          </v-simple-table>
        </v-card-text>
        <v-card-actions>
          <v-spacer></v-spacer>
          <v-btn text :disabled="saving" @click="confirm_dialog = false">{{ __('Back') }}</v-btn>
          <v-btn color="success" :loading="saving" @click="submit">{{ __('Confirm') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </v-row>
</template>

<script>
import { evntBus } from '../../bus';
import format from '../../format';

const API = 'posawesome.posawesome.api.expense_receipt.';

export default {
  mixins: [format],
  data: () => ({
    types: {
      Expense: {
        color: 'error',
        icon: 'mdi-arrow-up-bold',
        account_label: __('Expense'),
        mode_label: __('Paid From'),
        confirm_title: __('Post this expense?'),
      },
      Receipt: {
        color: 'success',
        icon: 'mdi-arrow-down-bold',
        account_label: __('Received Against'),
        mode_label: __('Received In'),
        confirm_title: __('Post this receipt?'),
      },
      'Bank Deposit': {
        color: 'info',
        icon: 'mdi-bank',
        account_label: __('Deposited To'),
        mode_label: __('Deposited From'),
        confirm_title: __('Post this bank deposit?'),
      },
    },
    dialog: false,
    confirm_dialog: false,
    options: null,
    entry: {},
    entries: [],
    from_date: '',
    to_date: '',
    loading: false,
    saving: false,
    headers: [
      { text: __('Date'), value: 'posting_date' },
      { text: __('Type'), value: 'entry_type' },
      { text: __('Account'), value: 'account' },
      { text: __('Mode of Payment'), value: 'mode_of_payment' },
      { text: __('Amount'), value: 'amount', align: 'end' },
      { text: __('Remarks'), value: 'remarks', sortable: false },
      { text: __('Journal Entry'), value: 'name' },
    ],
  }),

  computed: {
    type() {
      return this.types[this.entry.entry_type] || {};
    },
    accounts() {
      return this.options.accounts[this.entry.entry_type] || [];
    },
    account_items() {
      const used = this.accounts
        .filter((d) => d.usage)
        .sort((a, b) => b.usage - a.usage)
        .slice(0, 10);
      if (!used.length) return this.accounts;
      return [
        { header: __('Frequently used') },
        ...used,
        { divider: true },
        { header: __('All') },
        ...this.accounts.filter((d) => !used.includes(d)),
      ];
    },
    summary() {
      const account = this.accounts.find((d) => d.name == this.entry.account);
      const rows = [
        {
          label: this.type.account_label,
          value: account && account.account_name,
        },
        {
          label: this.type.mode_label,
          value: this.entry.mode_of_payment,
        },
        {
          label: __('Date'),
          value: this.format_date(this.entry.posting_date),
          warn: this.entry.posting_date != this.options.today,
        },
        { label: __('Cost Center'), value: this.options.cost_center },
      ];
      if (this.entry.remarks) {
        rows.push({ label: __('Remarks'), value: this.entry.remarks });
      }
      return rows;
    },
  },

  watch: {
    'entry.entry_type'() {
      this.entry.account = this.default_account(this.entry.entry_type);
    },
  },

  methods: {
    open() {
      frappe.call({
        method: API + 'get_entry_options',
        freeze: true,
        callback: (r) => {
          if (!r.message) return;
          this.options = r.message;
          this.from_date = this.to_date = r.message.today;
          this.reset_entry('Expense');
          this.load_entries();
          this.dialog = true;
        },
      });
    },
    reset_entry(entry_type) {
      const { default_mode_of_payment, modes_of_payment, today } = this.options;
      this.entry = {
        entry_type,
        account: this.default_account(entry_type),
        mode_of_payment: modes_of_payment.includes(default_mode_of_payment)
          ? default_mode_of_payment
          : null,
        amount: null,
        posting_date: today,
        remarks: '',
      };
    },
    default_account(entry_type) {
      if (entry_type != 'Bank Deposit') return null;
      const accounts = this.options.accounts[entry_type];
      const used = accounts.filter((d) => d.usage);
      const choices = used.length ? used : accounts;
      return choices.length == 1 ? choices[0].name : null;
    },
    load_entries() {
      if (!this.from_date || !this.to_date) return;
      const args = { from_date: this.from_date, to_date: this.to_date };
      this.loading = true;
      frappe.call({
        method: API + 'get_entries',
        args,
        callback: (r) => {
          // ignore a slow reply for dates that are no longer selected
          if (args.from_date == this.from_date && args.to_date == this.to_date) {
            this.entries = r.message || [];
          }
        },
        always: () => {
          this.loading = false;
        },
      });
    },
    review() {
      const { account, mode_of_payment, amount, posting_date } = this.entry;
      let error;
      if (!account) {
        error = __('Please select {0}', [this.type.account_label]);
      } else if (!mode_of_payment) {
        error = __('Please select the mode of payment');
      } else if (!(flt(amount, 2) > 0)) {
        error = __('Please enter the amount');
      } else if (!posting_date || posting_date > this.options.today) {
        error = __('Please enter a valid date');
      }
      if (error) {
        evntBus.$emit('show_mesage', { text: error, color: 'error' });
        return;
      }
      this.confirm_dialog = true;
    },
    submit() {
      if (this.saving) return;
      this.saving = true;
      const { entry_type, posting_date } = this.entry;
      frappe.call({
        method: API + 'create_entry',
        args: { ...this.entry, pos_opening_shift: this.options.pos_opening_shift },
        callback: (r) => {
          if (!r.message) return;
          evntBus.$emit('show_mesage', {
            text: __('Journal Entry {0} posted', [r.message]),
            color: 'success',
          });
          if (posting_date < this.from_date) this.from_date = posting_date;
          if (posting_date > this.to_date) this.to_date = posting_date;
          this.reset_entry(entry_type);
          this.load_entries();
        },
        always: () => {
          this.saving = false;
          this.confirm_dialog = false;
        },
      });
    },
    total(entry_type) {
      return this.entries
        .filter((d) => d.entry_type == entry_type && d.docstatus == 1)
        .reduce((sum, d) => sum + flt(d.amount), 0);
    },
    money(value) {
      const { currency } = this.options;
      return (
        this.currencySymbol(currency) +
        ' ' +
        format_number(flt(value), get_number_format(currency), 2)
      );
    },
    format_date(value) {
      return value ? frappe.datetime.str_to_user(value) : '';
    },
  },

  created() {
    evntBus.$on('open_expense_receipt', this.open);
  },
  beforeDestroy() {
    evntBus.$off('open_expense_receipt', this.open);
  },
};
</script>
