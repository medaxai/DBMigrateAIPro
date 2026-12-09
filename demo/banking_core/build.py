"""Generate the BANKCORE core-banking schema (metadata only).

The schema is a test source for Oracle -> PostgreSQL conversion: about 240
tables across 12 banking domains, every Oracle column type, every constraint
kind, and every PK style (sequence + trigger, sequence DEFAULT, identity).

    python demo/banking_core/build.py      # writes sql/02,03,05,06,11,14
    python demo/banking_core/apply.py      # applies sql/*.sql to Oracle

Table spec:  NAME | comment | col type [flags]; ... [| pk=a,b]
types  c<n> VARCHAR2  n<n> NVARCHAR2  ch<n> CHAR  int NUMBER(10)  num NUMBER
       amt NUMBER(20,4)  amt0 (>= 0)  rate NUMBER(12,8)  pct (0..100)  qty NUMBER(18,6)
       yr NUMBER(4)  flag CHAR(1) Y/N  st:A/B/C status  d DATE  ts TIMESTAMP(6)
       tstz WITH TIME ZONE  tsl WITH LOCAL TIME ZONE  iym/ids INTERVAL
       clob nclob blob bfile  json (CLOB IS JSON)  jsonv (VARCHAR2 IS JSON)  xml
       raw<n>  bf BINARY_FLOAT  bd BINARY_DOUBLE  flt FLOAT  rid ROWID  urid UROWID
       geo SDO_GEOMETRY  addr ADDRESS_T  phones PHONE_LIST_T  money MONEY_T
       >TABLE  foreign key (NUMBER(18)); >TABLE? nullable; >TABLE~ ON DELETE CASCADE
flags  !  NOT NULL     u  UNIQUE     d=<expr>  DEFAULT
"""

from __future__ import annotations

import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SQL = HERE / "sql"

SPEC = r"""
# ---------------------------------------------------------------- reference data
COUNTRY | ISO 3166 countries | iso2 ch2 !u; iso3 ch3 !u; country_name c100 !; dial_code c6; region c30; is_sanctioned flag; fatf_risk st:LOW/MEDIUM/HIGH
CURRENCY | ISO 4217 currencies | iso_code ch3 !u; currency_name c60 !; minor_units int d=2; symbol n5; country_id >COUNTRY?; is_active flag d='Y'
LANGUAGE | Supported languages | lang_code c8 !u; lang_name n60 !; is_rtl flag
BRANCH_REGION | Regional hierarchy | region_code c10 !u; region_name c100 !; parent_region_id >BRANCH_REGION?; head_office flag
BRANCH | Bank branches | branch_code c10 !u; branch_name c120 !; branch_region_id >BRANCH_REGION; branch_address addr; location geo; ifsc_code c11 u; opened_on d; branch_type st:FULL/SATELLITE/EXTENSION/DIGITAL; cash_limit amt0
HOLIDAY_CALENDAR | Holiday calendars | calendar_code c10 !u; calendar_name c80 !; country_id >COUNTRY
HOLIDAY | Calendar holidays | holiday_calendar_id >HOLIDAY_CALENDAR~; holiday_date d !; holiday_name c80; is_half_day flag
BANK | Correspondent banks | bank_code c20 !u; bank_name c200 !; country_id >COUNTRY; lei_code ch20 u; rating c5
BANK_BIC | BIC directory | bank_id >BANK~; bic_code c11 !u; branch_info c100; is_primary flag
PRODUCT_FAMILY | Product families | family_code c10 !u; family_name c100 !; line_of_business st:RETAIL/SME/CORPORATE/TREASURY
PRODUCT | Banking products | product_code c20 !u; product_name c150 !; product_family_id >PRODUCT_FAMILY; currency_id >CURRENCY; launch_date d; retire_date d; min_balance amt0; product_rules json; tenure_range iym
PRODUCT_PARAM | Product parameters | product_id >PRODUCT~; param_code c40 !; param_value c400; value_type st:NUMBER/TEXT/DATE/FLAG; effective_from d !; effective_to d
INTEREST_RATE_TYPE | Rate types | rate_type_code c20 !u; description c200; is_floating flag; compounding st:DAILY/MONTHLY/QUARTERLY/ANNUAL/NONE
BENCHMARK_RATE | Benchmark rates (SOFR, MCLR) | benchmark_code c20 !u; benchmark_name c100 !; currency_id >CURRENCY; tenor ids; publisher c60
BENCHMARK_RATE_HIST | Benchmark rate history | benchmark_rate_id >BENCHMARK_RATE~; rate_date d !; rate_value rate !; published_at tstz
FEE_TYPE | Fee catalogue | fee_code c20 !u; fee_name c120 !; calc_method st:FLAT/PERCENT/SLAB/TIERED; gl_income_code c20; taxable flag d='Y'
TAX_CODE | Tax codes | tax_code c20 !u; tax_name c100 !; country_id >COUNTRY; tax_kind st:VAT/GST/WHT/STAMP/TDS
TAX_RATE | Tax rates by period | tax_code_id >TAX_CODE~; rate_pct pct !; valid_from d !; valid_to d
INDUSTRY_CODE | Industry classification | isic_code c10 !u; industry_name c200 !; parent_industry_id >INDUSTRY_CODE?; risk_weight pct
OCCUPATION | Occupations | occupation_code c10 !u; occupation_name c150 !; high_risk flag
DOCUMENT_TYPE | Document types | doc_type_code c20 !u; doc_type_name c120 !; is_identity flag; is_address_proof flag; retention_years int
REASON_CODE | Reason codes | reason_code c20 !u; reason_text c300 !; reason_group st:REJECT/REVERSAL/CLOSURE/BLOCK/WAIVER
CHANNEL | Delivery channels | channel_code c20 !u; channel_name c80 !; is_digital flag; daily_limit amt0
MCC_CODE | Merchant category codes | mcc ch4 !u; mcc_description c200 !; is_cash_like flag; risk_level st:LOW/MEDIUM/HIGH
SYSTEM_PARAMETER | System parameters | param_key c80 !u; param_value c4000; is_encrypted flag; updated_reason c300
LOOKUP_TYPE | Generic lookup types | lookup_type c40 !u; description c200; is_system flag d='Y'
LOOKUP_VALUE | Generic lookup values | lookup_type_id >LOOKUP_TYPE~; lookup_code c40 !; meaning n200 !; display_seq int; enabled flag d='Y'
# ---------------------------------------------------------------- party / customer
PARTY | Party master (customers, counterparties) | party_ref c30 !u; party_kind st:INDIVIDUAL/CORPORATE/GOVERNMENT/BANK; display_name n200 !; legal_name n300; home_address addr; phones phones; country_id >COUNTRY; tax_residency_id >COUNTRY?; onboarded_at tsl
SEGMENT | Customer segments | segment_code c20 !u; segment_name c100 !; min_relationship_value amt0; service_model st:MASS/AFFLUENT/PRIVATE/SME/CORPORATE
CUSTOMER | Customer master | customer_no c20 !u; party_id >PARTY u; home_branch_id >BRANCH; segment_id >SEGMENT?; customer_status st:PROSPECT/ACTIVE/DORMANT/BLOCKED/CLOSED; kyc_status st:PENDING/VERIFIED/EXPIRED/REJECTED; risk_rating st:LOW/MEDIUM/HIGH/VERY_HIGH; relationship_since d; preferred_language_id >LANGUAGE?; credit_score int; total_relationship_value amt; customer_attrs json
CUSTOMER_INDIVIDUAL | Individual customer details | customer_id >CUSTOMER~ u; first_name n100 !; middle_name n100; last_name n100 !; birth_date d !; gender st:M/F/X/U; marital_status st:SINGLE/MARRIED/DIVORCED/WIDOWED/OTHER; nationality_id >COUNTRY; occupation_id >OCCUPATION?; mothers_maiden_name n100; is_minor flag; is_pep flag; deceased_on d
CUSTOMER_CORPORATE | Corporate customer details | customer_id >CUSTOMER~ u; registration_no c40 !u; incorporation_date d; legal_form st:LLC/PLC/PARTNERSHIP/SOLE/TRUST/NGO; industry_code_id >INDUSTRY_CODE; annual_turnover amt0; employee_count int; listed_exchange c20; website c200
CUSTOMER_ADDRESS | Customer addresses | customer_id >CUSTOMER~; address_type st:HOME/WORK/MAILING/REGISTERED; address addr !; geo_point geo; valid_from d !; valid_to d; is_verified flag
CUSTOMER_CONTACT | Contact points | customer_id >CUSTOMER~; contact_type st:MOBILE/EMAIL/PHONE/FAX; contact_value c200 !; is_primary flag; verified_at ts; opted_out flag
CUSTOMER_IDENTIFICATION | Identity documents | customer_id >CUSTOMER~; document_type_id >DOCUMENT_TYPE; document_no c60 !; issuing_country_id >COUNTRY; issue_date d; expiry_date d; document_hash raw32; is_primary flag
CUSTOMER_RELATIONSHIP | Customer-to-customer links | customer_id >CUSTOMER~; related_customer_id >CUSTOMER; relationship_type st:SPOUSE/PARENT/CHILD/DIRECTOR/SHAREHOLDER/GUARANTOR/EMPLOYER; share_pct pct; since_date d
CUSTOMER_EMPLOYMENT | Employment history | customer_id >CUSTOMER~; employer_name c200 !; designation c100; employment_type st:SALARIED/SELF_EMPLOYED/RETIRED/STUDENT/UNEMPLOYED; start_date d; end_date d; employment_length iym
CUSTOMER_INCOME | Declared income | customer_id >CUSTOMER~; income_year yr !; gross_income amt0; net_income amt0; income_currency_id >CURRENCY; source_of_funds c200; verified flag
CUSTOMER_PREFERENCE | Preferences | customer_id >CUSTOMER~; pref_key c60 !; pref_value c400; channel_id >CHANNEL?
CUSTOMER_CONSENT | Privacy consents | customer_id >CUSTOMER~; consent_type st:MARKETING/DATA_SHARING/CREDIT_BUREAU/PROFILING; granted flag !; granted_at tstz; withdrawn_at tstz; consent_text nclob; consent_version c10
CUSTOMER_NOTE | Relationship-manager notes | customer_id >CUSTOMER~; note_text nclob !; note_category st:GENERAL/COMPLAINT/SALES/RISK; is_confidential flag
CUSTOMER_DOCUMENT | Scanned documents | customer_id >CUSTOMER~; document_type_id >DOCUMENT_TYPE; file_name c260 !; mime_type c100; content blob; content_sha256 raw32; page_count int; ocr_text clob
CUSTOMER_PHOTO | Customer photographs | customer_id >CUSTOMER~ u; photo blob !; thumbnail raw2000; captured_at ts; capture_device c100
CUSTOMER_SIGNATURE | Specimen signatures | customer_id >CUSTOMER~; signature_image blob !; signature_vector bd; valid_from d !; valid_to d
BENEFICIAL_OWNER | Ultimate beneficial owners | customer_id >CUSTOMER~; owner_party_id >PARTY; ownership_pct pct !; control_type st:DIRECT/INDIRECT/VOTING/OTHER; verified_on d
AUTHORIZED_SIGNATORY | Corporate signatories | customer_id >CUSTOMER~; signatory_party_id >PARTY; signing_limit amt0; signing_rule st:SINGLY/JOINTLY/ANY_TWO; valid_from d !; valid_to d
CUSTOMER_GROUP | Customer groups (conglomerates) | group_code c20 !u; group_name c200 !; group_limit amt0; lead_customer_id >CUSTOMER?
CUSTOMER_GROUP_MEMBER | Group membership | customer_group_id >CUSTOMER_GROUP~; customer_id >CUSTOMER; joined_on d | pk=customer_group_id,customer_id
NOMINEE | Nominees | customer_id >CUSTOMER~; nominee_name n200 !; relationship c40; share_pct pct; birth_date d; nominee_address addr
GUARDIAN | Guardians of minors | customer_id >CUSTOMER~; guardian_customer_id >CUSTOMER; guardian_type st:NATURAL/LEGAL/COURT_APPOINTED; valid_to d
CUSTOMER_RISK_PROFILE | Customer risk factors | customer_id >CUSTOMER~ u; overall_score qty; score_band st:LOW/MEDIUM/HIGH/VERY_HIGH; last_reviewed tstz; next_review d; factor_detail json
# ---------------------------------------------------------------- KYC / AML / compliance
KYC_CASE | KYC review cases | customer_id >CUSTOMER; case_type st:ONBOARDING/PERIODIC/TRIGGER/REMEDIATION; case_status st:OPEN/IN_REVIEW/APPROVED/REJECTED/ESCALATED; opened_at ts !; due_at ts; closed_at ts; assigned_to c30; sla_window ids
KYC_CHECK | KYC checks within a case | kyc_case_id >KYC_CASE~; check_code c40 !; check_result st:PASS/FAIL/REFER/NA; checked_at ts; evidence json
KYC_DOCUMENT_VERIFICATION | Document verification results | kyc_case_id >KYC_CASE~; customer_document_id >CUSTOMER_DOCUMENT; verification_method st:MANUAL/OCR/NFC/VIDEO; match_score qty; verified flag; vendor_response xml
PEP_LIST | Politically exposed persons | full_name n300 !; country_id >COUNTRY; position_held c200; pep_level st:DOMESTIC/FOREIGN/IO/RCA; listed_on d; source_ref c100
SANCTION_LIST | Sanction list sources | list_code c20 !u; list_name c200 !; authority c100; last_refreshed tstz
SANCTION_LIST_ENTRY | Sanction list entries | sanction_list_id >SANCTION_LIST~; entry_ref c60 !; entity_name n400 !; entity_type st:PERSON/ENTITY/VESSEL/AIRCRAFT; aliases clob; birth_info c200; programs c400; raw_record xml
SCREENING_REQUEST | Name screening requests | party_id >PARTY; requested_at ts !; screening_type st:ONBOARDING/BATCH/PAYMENT; request_payload json; total_hits int d=0; screening_status st:QUEUED/DONE/FAILED
SCREENING_HIT | Screening hits | screening_request_id >SCREENING_REQUEST~; sanction_list_entry_id >SANCTION_LIST_ENTRY?; pep_list_id >PEP_LIST?; match_score qty !; disposition st:OPEN/FALSE_POSITIVE/TRUE_MATCH/ESCALATED; disposed_by c30; disposed_at ts
AML_RULE | AML monitoring rules | rule_code c30 !u; rule_name c200 !; rule_category st:STRUCTURING/VELOCITY/GEOGRAPHY/PROFILE/ROUND_AMOUNT; rule_sql clob; lookback ids; is_active flag d='Y'; severity int
AML_RULE_PARAM | AML rule parameters | aml_rule_id >AML_RULE~; param_name c60 !; param_value c400 !; param_type st:NUMBER/TEXT/LIST
AML_ALERT | AML alerts | aml_rule_id >AML_RULE; customer_id >CUSTOMER; alert_score qty; alert_status st:NEW/ASSIGNED/CLOSED/ESCALATED/SAR_FILED; generated_at ts !; alert_context json
AML_ALERT_TXN | Transactions behind an alert | aml_alert_id >AML_ALERT~; txn_header_id >TXN_HEADER; contribution_pct pct | pk=aml_alert_id,txn_header_id
AML_CASE | AML investigation cases | case_no c30 !u; customer_id >CUSTOMER; case_status st:OPEN/INVESTIGATING/CLOSED/REPORTED; priority st:LOW/MEDIUM/HIGH/CRITICAL; opened_at ts !; closed_at ts; investigator c30; total_amount amt
AML_CASE_NOTE | Case notes | aml_case_id >AML_CASE~; note_text clob !; note_type st:FINDING/ACTION/DECISION; attachments blob
SAR_REPORT | Suspicious activity reports | aml_case_id >AML_CASE; report_ref c40 !u; filed_at tstz; regulator_ack c100; report_xml xml !; report_status st:DRAFT/FILED/ACKNOWLEDGED/REJECTED
CTR_REPORT | Cash transaction reports | customer_id >CUSTOMER; report_date d !; total_cash_in amt0; total_cash_out amt0; report_payload json; filed flag
FATCA_CLASSIFICATION | FATCA classification | customer_id >CUSTOMER~ u; fatca_status st:US_PERSON/NON_US/RECALCITRANT/EXEMPT; giin c19; w_form c10; classified_on d
CRS_REPORT | CRS reporting | customer_id >CUSTOMER; reporting_year yr !; jurisdiction_id >COUNTRY; account_balance amt; reported_xml xml
# ---------------------------------------------------------------- accounts / deposits
ACCOUNT | Customer accounts | account_no c34 !u; iban c34 u; customer_id >CUSTOMER; product_id >PRODUCT; branch_id >BRANCH; currency_id >CURRENCY; account_status st:PENDING/ACTIVE/DORMANT/FROZEN/CLOSED; opened_on d !; closed_on d; ownership_type st:SINGLE/JOINT_ANY/JOINT_ALL/CORPORATE; interest_rate rate; overdraft_allowed flag; available_balance amt; ledger_balance amt; balance_money money; account_flags raw4
ACCOUNT_HOLDER | Joint holders | account_id >ACCOUNT~; customer_id >CUSTOMER; holder_role st:PRIMARY/JOINT/POA/MINOR; holder_seq int | pk=account_id,customer_id
ACCOUNT_BALANCE | Current balances by type | account_id >ACCOUNT~; balance_type st:LEDGER/AVAILABLE/BLOCKED/UNCLEARED/ACCRUED; balance_amount amt !; as_of tstz !
ACCOUNT_LIMIT | Account limits | account_id >ACCOUNT~; limit_type st:DAILY_WITHDRAWAL/DAILY_TRANSFER/POS/ATM/ONLINE; limit_amount amt0 !; used_amount amt0 d=0; reset_period ids
ACCOUNT_MANDATE | Operating mandates | account_id >ACCOUNT~; mandate_text clob; signatories_required int d=1; max_amount_single amt0; valid_from d !
ACCOUNT_STATUS_HIST | Status history | account_id >ACCOUNT~; old_status c20; new_status c20 !; reason_code_id >REASON_CODE?; changed_at ts !; changed_by c30
ACCOUNT_LIEN | Liens | account_id >ACCOUNT~; lien_amount amt0 !; lien_reason c200; lien_reference c40; placed_on d !; release_on d; lien_status st:ACTIVE/RELEASED/INVOKED
ACCOUNT_HOLD | Holds (cheque, legal) | account_id >ACCOUNT~; hold_type st:CHEQUE/LEGAL/FRAUD/COURT/REGULATORY; hold_amount amt0; placed_at ts !; expires_at ts; hold_ref c40
ACCOUNT_NOMINEE | Account nominees | account_id >ACCOUNT~; nominee_id >NOMINEE; share_pct pct | pk=account_id,nominee_id
ACCOUNT_STATEMENT | Generated statements | account_id >ACCOUNT~; period_from d !; period_to d !; opening_balance amt; closing_balance amt; statement_pdf blob; statement_text clob; generated_at ts; delivery_status st:PENDING/SENT/FAILED/SUPPRESSED
STATEMENT_LINE | Statement lines | account_statement_id >ACCOUNT_STATEMENT~; line_no int !; value_date d; narrative c400; debit_amount amt0; credit_amount amt0; running_balance amt
CHEQUE_BOOK | Cheque books | account_id >ACCOUNT~; series_from int !; series_to int !; issued_on d; delivery_mode st:BRANCH/COURIER/POST; book_status st:REQUESTED/ISSUED/EXHAUSTED/CANCELLED
CHEQUE_LEAF | Cheque leaves | cheque_book_id >CHEQUE_BOOK~; cheque_no int !; leaf_status st:UNUSED/PRESENTED/PAID/RETURNED/STOPPED; presented_amount amt0; presented_on d; micr_line c60
STOP_PAYMENT | Stop-payment instructions | account_id >ACCOUNT~; cheque_from int !; cheque_to int; reason_code_id >REASON_CODE; requested_at ts !; fee_charged amt0
STANDING_INSTRUCTION | Standing orders | account_id >ACCOUNT~; beneficiary_id >BENEFICIARY; amount amt0 !; frequency st:DAILY/WEEKLY/MONTHLY/QUARTERLY/YEARLY; next_run d; end_date d; si_status st:ACTIVE/PAUSED/ENDED; retry_count int d=0
STANDING_INSTRUCTION_EXEC | SI executions | standing_instruction_id >STANDING_INSTRUCTION~; executed_at ts !; exec_status st:SUCCESS/FAILED/SKIPPED; txn_header_id >TXN_HEADER?; failure_reason c400
TERM_DEPOSIT | Fixed deposits | account_id >ACCOUNT~ u; principal amt0 !; interest_rate rate !; start_on d !; maturity_on d !; tenure iym; payout_frequency st:MONTHLY/QUARTERLY/MATURITY; maturity_instruction st:RENEW_ALL/RENEW_PRINCIPAL/CLOSE; maturity_amount amt0; is_tax_saver flag
TERM_DEPOSIT_ROLLOVER | Deposit rollovers | term_deposit_id >TERM_DEPOSIT~; rolled_on d !; old_rate rate; new_rate rate; rolled_principal amt0
RECURRING_DEPOSIT | Recurring deposits | account_id >ACCOUNT~ u; installment_amount amt0 !; installments_total int !; installments_paid int d=0; interest_rate rate; start_on d !; debit_account_id >ACCOUNT?
RD_INSTALLMENT | RD installments | recurring_deposit_id >RECURRING_DEPOSIT~; installment_no int !; due_on d !; paid_on d; penalty_amount amt0
SWEEP_RULE | Auto-sweep rules | source_account_id >ACCOUNT; target_account_id >ACCOUNT; threshold_amount amt0 !; sweep_direction st:IN/OUT/TWO_WAY; is_active flag d='Y'
OVERDRAFT_FACILITY | Overdraft facilities | account_id >ACCOUNT~; sanctioned_limit amt0 !; drawing_power amt0; interest_rate rate; review_date d; secured flag
DORMANCY_TRACK | Dormancy tracking | account_id >ACCOUNT~ u; last_customer_txn d; dormant_since d; unclaimed_since d; reactivated_on d
INTEREST_CAPITALIZATION | Interest capitalisation runs | account_id >ACCOUNT~; period_from d !; period_to d !; capitalized_amount amt; tax_withheld amt0; txn_header_id >TXN_HEADER?
# ---------------------------------------------------------------- transactions / GL
TXN_CODE | Transaction codes | txn_code c10 !u; description c200 !; dr_cr ch1; affects_balance flag d='Y'; is_reversible flag d='Y'; fee_type_id >FEE_TYPE?
TXN_BATCH | Posting batches | batch_ref c40 !u; batch_source st:BRANCH/ATM/POS/ONLINE/BATCH/SWIFT/INTERNAL; batch_status st:OPEN/POSTED/REJECTED/PARTIAL; item_count int; control_total amt; posted_at ts
TXN_REVERSAL | Reversals | original_txn_id >TXN_HEADER; reversal_txn_id >TXN_HEADER; reason_code_id >REASON_CODE; reversed_at ts !; approved_by c30
TXN_FEE | Fees applied | txn_header_id >TXN_HEADER~; fee_type_id >FEE_TYPE; fee_amount amt0 !; waived flag; waiver_reason c200
TXN_TAX | Taxes applied | txn_header_id >TXN_HEADER~; tax_code_id >TAX_CODE; taxable_amount amt0; tax_amount amt0 !
GL_CHART | Chart of accounts hierarchy | gl_code c20 !u; gl_name c200 !; parent_gl_chart_id >GL_CHART?; gl_type st:ASSET/LIABILITY/EQUITY/INCOME/EXPENSE; is_leaf flag; normal_balance ch1
COST_CENTER | Cost centres | cost_center_code c20 !u; cost_center_name c150 !; branch_id >BRANCH?; manager_name c100
PROFIT_CENTER | Profit centres | profit_center_code c20 !u; profit_center_name c150 !; segment_id >SEGMENT?
GL_ACCOUNT | GL accounts by branch & currency | gl_chart_id >GL_CHART; branch_id >BRANCH; currency_id >CURRENCY; cost_center_id >COST_CENTER?; gl_account_no c40 !u; is_suspense flag; is_blocked flag
GL_PERIOD | Accounting periods | period_code c10 !u; period_start d !; period_end d !; period_status st:OPEN/SOFT_CLOSED/CLOSED; fiscal_year yr
GL_JOURNAL | Journal headers | journal_no c30 !u; gl_period_id >GL_PERIOD; journal_type st:SYSTEM/MANUAL/ACCRUAL/REVALUATION/ADJUSTMENT; posting_date d !; description c400; journal_status st:DRAFT/POSTED/REVERSED; source_txn_batch_id >TXN_BATCH?
GL_JOURNAL_LINE | Journal lines | gl_journal_id >GL_JOURNAL~; line_no int !; gl_account_id >GL_ACCOUNT; debit_amount amt0 d=0; credit_amount amt0 d=0; lcy_amount amt; profit_center_id >PROFIT_CENTER?; narrative c400
GL_BALANCE | GL balances per period | gl_account_id >GL_ACCOUNT; gl_period_id >GL_PERIOD; opening_balance amt d=0; period_debits amt d=0; period_credits amt d=0; closing_balance amt d=0 | pk=gl_account_id,gl_period_id
GL_MAPPING | Product to GL mapping | product_id >PRODUCT; txn_code_id >TXN_CODE; dr_gl_chart_id >GL_CHART; cr_gl_chart_id >GL_CHART; effective_from d !
SUSPENSE_ENTRY | Suspense entries | gl_account_id >GL_ACCOUNT; txn_header_id >TXN_HEADER?; amount amt !; entry_status st:OPEN/CLEARED/WRITTEN_OFF; aged_days int; cleared_at ts
EOD_RUN | End-of-day runs | business_date d !u; started_at ts !; finished_at ts; run_status st:RUNNING/COMPLETED/FAILED/ABORTED; elapsed ids
EOD_STEP | EOD steps | eod_run_id >EOD_RUN~; step_seq int !; step_name c100 !; step_status st:PENDING/RUNNING/DONE/FAILED/SKIPPED; rows_processed int; started_at ts; finished_at ts; error_text clob
INTER_BRANCH_TXN | Inter-branch settlement | from_branch_id >BRANCH; to_branch_id >BRANCH; txn_header_id >TXN_HEADER; amount amt !; settled flag; settled_on d
# ---------------------------------------------------------------- loans
LOAN_PRODUCT | Loan product terms | product_id >PRODUCT~ u; loan_kind st:HOME/AUTO/PERSONAL/EDUCATION/SME/CORPORATE/GOLD; min_amount amt0; max_amount amt0; min_tenure iym; max_tenure iym; interest_rate_type_id >INTEREST_RATE_TYPE; max_ltv_pct pct; processing_fee_pct pct
LOAN_APPLICATION | Loan applications | application_no c30 !u; customer_id >CUSTOMER; loan_product_id >LOAN_PRODUCT; requested_amount amt0 !; requested_tenure iym; purpose c300; channel_id >CHANNEL?; app_status st:DRAFT/SUBMITTED/UNDERWRITING/APPROVED/REJECTED/WITHDRAWN/DISBURSED; submitted_at tstz; application_data json
LOAN_APPLICANT | Co-applicants | loan_application_id >LOAN_APPLICATION~; customer_id >CUSTOMER; applicant_role st:PRIMARY/CO_APPLICANT/GUARANTOR; income_considered amt0 | pk=loan_application_id,customer_id
LOAN_APP_DOCUMENT | Application documents | loan_application_id >LOAN_APPLICATION~; document_type_id >DOCUMENT_TYPE; file_name c260; content blob; received_on d; doc_status st:PENDING/RECEIVED/VERIFIED/REJECTED
CREDIT_SCORE | Bureau credit scores | customer_id >CUSTOMER; bureau_name c40 !; score int !; score_band c10; pulled_at tstz !; valid_until d
CREDIT_BUREAU_REPORT | Raw bureau reports | credit_score_id >CREDIT_SCORE~ u; report_xml xml; report_json json; report_pdf blob
LOAN_UNDERWRITING | Underwriting decisions | loan_application_id >LOAN_APPLICATION~ u; foir_pct pct; dscr qty; ltv_pct pct; risk_grade c5; decision st:APPROVE/DECLINE/REFER/COUNTER; decided_by c30; decided_at ts; conditions clob; scorecard json
LOAN_SANCTION | Sanction letters | loan_application_id >LOAN_APPLICATION~ u; sanctioned_amount amt0 !; sanctioned_rate rate !; sanctioned_tenure iym !; valid_until d; letter_pdf blob; accepted_on d
LOAN_ACCOUNT | Loan accounts | account_id >ACCOUNT~ u; loan_application_id >LOAN_APPLICATION u; principal_outstanding amt0; interest_outstanding amt0; penal_outstanding amt0; emi_amount amt0; next_due_date d; days_past_due int d=0; asset_class st:STANDARD/SMA0/SMA1/SMA2/SUBSTANDARD/DOUBTFUL/LOSS; disbursed_amount amt0; maturity_date d; benchmark_rate_id >BENCHMARK_RATE?; spread_bps int
LOAN_DISBURSEMENT | Disbursements | loan_account_id >LOAN_ACCOUNT~; tranche_no int !; amount amt0 !; disbursed_on d !; payee_account_no c34; txn_header_id >TXN_HEADER?
LOAN_SCHEDULE | Repayment schedule | loan_account_id >LOAN_ACCOUNT~; installment_no int !; due_date d !; principal_due amt0; interest_due amt0; emi_due amt0; principal_paid amt0 d=0; interest_paid amt0 d=0; paid_on d; installment_status st:DUE/PAID/PARTIAL/OVERDUE/WAIVED
LOAN_REPAYMENT | Repayments received | loan_account_id >LOAN_ACCOUNT~; received_on d !; amount amt0 !; repayment_mode st:AUTO_DEBIT/CASH/CHEQUE/TRANSFER/ONLINE; txn_header_id >TXN_HEADER?
LOAN_REPAYMENT_ALLOC | Repayment allocation | loan_repayment_id >LOAN_REPAYMENT~; loan_schedule_id >LOAN_SCHEDULE; component st:PENAL/FEE/INTEREST/PRINCIPAL; allocated_amount amt0 !
LOAN_RATE_RESET | Floating-rate resets | loan_account_id >LOAN_ACCOUNT~; reset_on d !; old_rate rate; new_rate rate !; new_emi amt0; reset_reason c200
LOAN_PREPAYMENT | Prepayments / foreclosures | loan_account_id >LOAN_ACCOUNT~; prepaid_on d !; amount amt0 !; penalty amt0; prepayment_type st:PART/FULL; option_chosen st:REDUCE_EMI/REDUCE_TENURE
LOAN_RESTRUCTURE | Restructuring events | loan_account_id >LOAN_ACCOUNT~; restructured_on d !; old_terms json; new_terms json !; moratorium iym; approved_by c30
LOAN_NPA_CLASSIFICATION | Asset-class history | loan_account_id >LOAN_ACCOUNT~; classified_on d !; old_class c20; new_class c20 !; dpd_at_classification int
LOAN_PROVISION | Provisioning | loan_account_id >LOAN_ACCOUNT~; provision_date d !; provision_pct pct; provision_amount amt0 !; ecl_stage int; pd_value bd; lgd_value bd; ead_value amt
LOAN_WRITE_OFF | Write-offs | loan_account_id >LOAN_ACCOUNT~ u; written_off_on d !; principal_written_off amt0; interest_written_off amt0; approved_by c30
LOAN_RECOVERY | Post write-off recoveries | loan_account_id >LOAN_ACCOUNT~; recovered_on d !; amount amt0 !; recovery_source st:CUSTOMER/COLLATERAL/LEGAL/AGENCY/INSURANCE
COLLECTION_CASE | Collections cases | loan_account_id >LOAN_ACCOUNT; bucket st:B1/B2/B3/B4/B5; assigned_agency c100; opened_on d !; closed_on d; case_status st:OPEN/PROMISE/SETTLED/LEGAL/CLOSED
COLLECTION_ACTION | Collection actions | collection_case_id >COLLECTION_CASE~; action_type st:CALL/SMS/VISIT/NOTICE/LEGAL; action_at ts !; outcome c200; promise_amount amt0; promise_date d; geo_tag geo
GUARANTOR | Loan guarantors | loan_account_id >LOAN_ACCOUNT~; party_id >PARTY; guarantee_amount amt0; guarantee_deed blob
LOAN_INSURANCE | Credit-life insurance | loan_account_id >LOAN_ACCOUNT~; insurer_name c200; policy_no c40 !; sum_assured amt0; premium amt0; valid_to d
LOAN_COVENANT | Covenants | loan_account_id >LOAN_ACCOUNT~; covenant_code c40 !; covenant_text clob; threshold_value qty; test_frequency st:MONTHLY/QUARTERLY/ANNUAL; last_tested d; is_breached flag
# ---------------------------------------------------------------- collateral
COLLATERAL_TYPE | Collateral types | collateral_type_code c20 !u; type_name c100 !; haircut_pct pct; revaluation_frequency iym
COLLATERAL | Collateral master | collateral_ref c30 !u; collateral_type_id >COLLATERAL_TYPE; owner_party_id >PARTY; market_value amt0; currency_id >CURRENCY; last_valued_on d; collateral_status st:ACTIVE/RELEASED/INVOKED
COLLATERAL_VALUATION | Valuations | collateral_id >COLLATERAL~; valued_on d !; valuer_name c200; valuation_amount amt0 !; report blob
PROPERTY_COLLATERAL | Real-estate collateral | collateral_id >COLLATERAL~ u; property_address addr !; parcel_boundary geo; built_up_area qty; title_deed_no c60; registration_xml xml
VEHICLE_COLLATERAL | Vehicle collateral | collateral_id >COLLATERAL~ u; registration_no c20 !u; make_model c100; manufacture_year yr; chassis_no c40; engine_no c40
SECURITIES_COLLATERAL | Pledged securities | collateral_id >COLLATERAL~; isin ch12 !; quantity qty !; pledge_ref c40; depository c40
COLLATERAL_LINK | Collateral to loan links | collateral_id >COLLATERAL; loan_account_id >LOAN_ACCOUNT; allocated_value amt0; charge_rank st:FIRST/SECOND/PARI_PASSU | pk=collateral_id,loan_account_id
INSURANCE_POLICY | Collateral insurance | collateral_id >COLLATERAL~; insurer_name c200 !; policy_no c40 !u; sum_insured amt0; valid_from d; valid_to d; policy_doc bfile
# ---------------------------------------------------------------- cards
CARD_PRODUCT | Card products | product_id >PRODUCT~ u; card_scheme st:VISA/MASTERCARD/RUPAY/AMEX/UNIONPAY; card_kind st:DEBIT/CREDIT/PREPAID/VIRTUAL; annual_fee amt0; reward_rate pct; grace_period ids
CARD_ACCOUNT | Credit-card accounts | account_id >ACCOUNT~ u; credit_limit amt0 !; cash_limit amt0; outstanding amt; min_due amt0; statement_day int; due_day int; apr_purchase rate; apr_cash rate
CARD | Cards | card_product_id >CARD_PRODUCT; account_id >ACCOUNT; customer_id >CUSTOMER; pan_token c32 !u; pan_last4 ch4 !; pan_encrypted raw64; expiry_month ch5 !; embossed_name c26; card_status st:ISSUED/ACTIVE/BLOCKED/HOTLISTED/EXPIRED/CLOSED; issued_on d; activated_at ts; is_contactless flag d='Y'
CARD_LIMIT | Card limits | card_id >CARD~; channel st:ATM/POS/ECOM/CONTACTLESS/INTL; daily_limit amt0; per_txn_limit amt0; enabled flag d='Y'
CARD_TRANSACTION | Posted card transactions | card_id >CARD; card_authorization_id >CARD_AUTHORIZATION?; merchant_id >MERCHANT?; posted_on d !; amount amt !; billing_amount amt; billing_currency_id >CURRENCY; mcc_code_id >MCC_CODE?; txn_type st:PURCHASE/CASH/REFUND/FEE/INTEREST/PAYMENT; is_emi flag
CARD_STATEMENT | Card statements | card_account_id >CARD_ACCOUNT~; statement_date d !; due_date d !; total_due amt; min_due amt0; previous_balance amt; statement_pdf blob
CARD_REWARD | Reward balances | card_account_id >CARD_ACCOUNT~ u; points_balance qty d=0; points_expiring qty; tier st:SILVER/GOLD/PLATINUM
CARD_REWARD_TXN | Reward movements | card_reward_id >CARD_REWARD~; card_transaction_id >CARD_TRANSACTION?; points qty !; movement st:EARN/REDEEM/EXPIRE/ADJUST; moved_at ts !
CARD_DISPUTE | Chargeback disputes | card_transaction_id >CARD_TRANSACTION; dispute_reason c40 !; disputed_amount amt0 !; raised_on d !; dispute_status st:OPEN/CHARGEBACK/REPRESENTMENT/ARBITRATION/WON/LOST; scheme_case_ref c40
CARD_DISPUTE_DOC | Dispute evidence | card_dispute_id >CARD_DISPUTE~; file_name c260; content blob; uploaded_at ts
CARD_BLOCK_HIST | Block / unblock history | card_id >CARD~; action st:BLOCK/UNBLOCK/HOTLIST/REISSUE; reason_code_id >REASON_CODE?; acted_at ts !; channel_id >CHANNEL?
MERCHANT | Acquired merchants | merchant_code c20 !u; merchant_name c200 !; mcc_code_id >MCC_CODE; settlement_account_id >ACCOUNT?; merchant_address addr; location geo; mdr_pct pct; onboarded_on d
MERCHANT_TERMINAL | POS terminals | merchant_id >MERCHANT~; terminal_id c16 !u; terminal_type st:POS/MPOS/SOFTPOS/ECOM; serial_no c40; installed_on d; terminal_status st:ACTIVE/INACTIVE/LOST
TOKEN_VAULT | PAN tokenisation vault | pan_token c32 !u; pan_cipher raw256 !; key_version int !; created_ts tstz; last_used_ts tstz
CARD_PIN_HIST | PIN change history | card_id >CARD~; pin_block_hash raw32 !; changed_at ts !; channel_id >CHANNEL?
# ---------------------------------------------------------------- payments
PAYMENT_NETWORK | Payment networks / rails | network_code c20 !u; network_name c100 !; settlement_type st:RTGS/DNS/INSTANT/CARD; cutoff_time ids; currency_id >CURRENCY?
BENEFICIARY_BANK | Beneficiary banks | bank_id >BANK?; bank_name c200 !; routing_code c20; swift_bic c11; country_id >COUNTRY
BENEFICIARY | Saved beneficiaries | customer_id >CUSTOMER~; beneficiary_name n200 !; account_no c34 !; beneficiary_bank_id >BENEFICIARY_BANK; nickname c60; cooling_until ts; daily_limit amt0; is_verified flag
PAYMENT_ORDER | Payment orders | payment_ref c40 !u; debit_account_id >ACCOUNT; beneficiary_id >BENEFICIARY?; payment_network_id >PAYMENT_NETWORK; amount amt0 !; currency_id >CURRENCY; value_date d !; purpose_code c10; remittance_info c400; pay_status st:CREATED/VALIDATED/SCREENING/SENT/SETTLED/REJECTED/RETURNED; priority st:NORMAL/URGENT; charges_bearer st:OUR/BEN/SHA; created_ts tstz !; fx_rate rate
PAYMENT_PARTY | Payment parties | payment_order_id >PAYMENT_ORDER~; party_role st:DEBTOR/CREDITOR/ULTIMATE_DEBTOR/ULTIMATE_CREDITOR/INTERMEDIARY; party_name n200; party_account c34; party_bic c11; party_address addr
PAYMENT_STATUS_HIST | Payment status history | payment_order_id >PAYMENT_ORDER~; old_status c20; new_status c20 !; changed_ts tstz !; reason_code_id >REASON_CODE?; detail c400
PAYMENT_MESSAGE | ISO 20022 messages | payment_order_id >PAYMENT_ORDER~; message_type c20 !; direction st:IN/OUT; message_xml xml !; message_id c40 !u; created_ts tstz
SWIFT_MESSAGE | SWIFT MT messages | message_ref c40 !u; mt_type c5 !; direction st:IN/OUT; sender_bic c11; receiver_bic c11; raw_text clob !; parsed_fields json; received_ts tstz; payment_order_id >PAYMENT_ORDER?
PAYMENT_ROUTING_RULE | Routing rules | rule_name c100 !; payment_network_id >PAYMENT_NETWORK; min_amount amt0; max_amount amt0; currency_id >CURRENCY?; priority_order int !; rule_condition clob; is_active flag d='Y'
BULK_PAYMENT_FILE | Bulk payment uploads | file_ref c40 !u; customer_id >CUSTOMER; file_name c260 !; file_content blob; file_format st:CSV/XML/JSON/MT101; record_count int; total_amount amt0; file_status st:UPLOADED/VALIDATED/PROCESSING/DONE/REJECTED; uploaded_ts tstz
BULK_PAYMENT_ITEM | Bulk payment items | bulk_payment_file_id >BULK_PAYMENT_FILE~; item_seq int !; payment_order_id >PAYMENT_ORDER?; raw_line c4000; item_status st:PENDING/CREATED/FAILED; error_text c400
DIRECT_DEBIT_MANDATE | Direct-debit mandates | mandate_ref c40 !u; account_id >ACCOUNT; creditor_name c200 !; creditor_id c40; max_amount amt0; frequency st:ADHOC/MONTHLY/QUARTERLY/YEARLY; valid_from d !; valid_to d; mandate_status st:ACTIVE/SUSPENDED/CANCELLED; mandate_image blob
DIRECT_DEBIT_COLLECTION | Direct-debit collections | direct_debit_mandate_id >DIRECT_DEBIT_MANDATE~; collection_date d !; amount amt0 !; collection_status st:SCHEDULED/COLLECTED/RETURNED/FAILED; return_reason c40
NOSTRO_ACCOUNT | Nostro accounts | bank_id >BANK; currency_id >CURRENCY; nostro_account_no c34 !u; gl_account_id >GL_ACCOUNT; book_balance amt; statement_balance amt
NOSTRO_RECON | Nostro reconciliation items | nostro_account_id >NOSTRO_ACCOUNT~; value_date d !; our_amount amt; their_amount amt; match_status st:MATCHED/UNMATCHED/PARTIAL/FORCE; matched_ref c40; swift_message_id >SWIFT_MESSAGE?
RTGS_SETTLEMENT | RTGS settlements | payment_order_id >PAYMENT_ORDER~ u; utr c22 !u; settled_ts tstz; central_bank_ref c40; settlement_amount amt0
INSTANT_PAY_ALIAS | Instant-payment aliases (VPA / proxy) | account_id >ACCOUNT~; alias_value c100 !u; alias_type st:MOBILE/EMAIL/VPA/TAXID; is_default flag; registered_ts tstz
BILLER | Billers | biller_code c20 !u; biller_name c200 !; category st:UTILITY/TELECOM/INSURANCE/TAX/EDUCATION/OTHER; settlement_account_id >ACCOUNT?; fetch_supported flag
BILL_PAYMENT | Bill payments | biller_id >BILLER; account_id >ACCOUNT; consumer_ref c60 !; amount amt0 !; paid_ts tstz; bill_status st:PENDING/PAID/FAILED/REFUNDED; payment_order_id >PAYMENT_ORDER?
PAYMENT_LIMIT_USAGE | Daily limit usage | account_id >ACCOUNT~; channel_id >CHANNEL; usage_date d !; used_amount amt0 d=0; txn_count int d=0
# ---------------------------------------------------------------- treasury / FX / trade
COUNTERPARTY | Treasury counterparties | party_id >PARTY u; counterparty_type st:BANK/CORPORATE/BROKER/CENTRAL_BANK/FUND; isda_signed flag; csa_signed flag; credit_rating c5
COUNTERPARTY_LIMIT | Counterparty limits | counterparty_id >COUNTERPARTY~; limit_type st:SETTLEMENT/PRESETTLEMENT/MONEY_MARKET/FX; limit_amount amt0 !; utilized amt0 d=0; currency_id >CURRENCY; review_on d
FX_RATE_QUOTE | Dealer FX quotes | currency_pair ch7 !; bid_rate rate !; ask_rate rate !; quoted_ts tstz !; source c20; valid_for ids
FX_DEAL | FX deals | deal_ref c30 !u; counterparty_id >COUNTERPARTY; deal_type st:SPOT/FORWARD/SWAP/NDF/OPTION; buy_currency_id >CURRENCY; sell_currency_id >CURRENCY; buy_amount amt0 !; sell_amount amt0 !; deal_rate rate !; trade_date d !; value_date d !; dealer c30; deal_status st:BOOKED/CONFIRMED/SETTLED/CANCELLED
MONEY_MARKET_DEAL | Money-market deals | deal_ref c30 !u; counterparty_id >COUNTERPARTY; deal_type st:CALL/TERM/REPO/REVERSE_REPO/CD/CP; principal amt0 !; currency_id >CURRENCY; interest_rate rate !; start_date d !; maturity_date d !; day_count st:ACT360/ACT365/30_360
BOND | Bond securities master | isin ch12 !u; issuer_name c200 !; coupon_rate rate; coupon_frequency int; issue_date d; maturity_date d !; face_value amt0; currency_id >CURRENCY; bond_type st:GOVT/CORPORATE/MUNICIPAL/SUPRANATIONAL; credit_rating c5
BOND_HOLDING | Bond holdings | bond_id >BOND; portfolio st:HTM/AFS/HFT; face_amount amt0 !; book_value amt; market_value amt; accrued_interest amt; acquired_on d
SECURITY_PRICE | Security prices | bond_id >BOND~; price_date d !; clean_price bd !; dirty_price bd; yield_pct bf
DEAL_CONFIRMATION | Deal confirmations | fx_deal_id >FX_DEAL?; money_market_deal_id >MONEY_MARKET_DEAL?; confirmation_ref c40 !u; confirmation_text clob; swift_message_id >SWIFT_MESSAGE?; matched flag
TREASURY_POSITION | Treasury positions | currency_id >CURRENCY; position_date d !; spot_position amt; forward_position amt; net_position amt; var_amount amt
LETTER_OF_CREDIT | Letters of credit | lc_no c30 !u; applicant_customer_id >CUSTOMER; beneficiary_name n200 !; advising_bank_id >BANK?; lc_amount amt0 !; currency_id >CURRENCY; issue_date d; expiry_date d !; lc_type st:SIGHT/USANCE/DEFERRED/STANDBY/REVOLVING; tolerance_pct pct; lc_terms clob; lc_status st:DRAFT/ISSUED/AMENDED/UTILIZED/EXPIRED/CANCELLED
LC_AMENDMENT | LC amendments | letter_of_credit_id >LETTER_OF_CREDIT~; amendment_no int !; amended_on d !; change_summary c400; new_amount amt0; new_expiry d; mt707_text clob
LC_DOCUMENT | Documents presented under LC | letter_of_credit_id >LETTER_OF_CREDIT~; document_type_id >DOCUMENT_TYPE; presented_on d; discrepancies clob; scan blob; doc_status st:RECEIVED/COMPLIANT/DISCREPANT/WAIVED
BANK_GUARANTEE | Bank guarantees | bg_no c30 !u; applicant_customer_id >CUSTOMER; beneficiary_name n200 !; bg_amount amt0 !; currency_id >CURRENCY; bg_type st:PERFORMANCE/FINANCIAL/BID/ADVANCE_PAYMENT; issue_date d; expiry_date d !; claim_expiry d; margin_pct pct
BILL_COLLECTION | Documentary collections | collection_ref c30 !u; customer_id >CUSTOMER; drawee_name n200; bill_amount amt0 !; currency_id >CURRENCY; tenor_days int; collection_type st:DP/DA/CLEAN; bill_status st:LODGED/ACCEPTED/PAID/RETURNED
TRADE_SHIPMENT | Shipment details | letter_of_credit_id >LETTER_OF_CREDIT?; bill_of_lading_no c40 !; vessel_name c100; port_of_loading c100; port_of_discharge c100; shipped_on d; route geo
# ---------------------------------------------------------------- channels / security / operations
APP_ROLE | Application roles | role_code c40 !u; role_name c100 !; is_privileged flag
APP_PERMISSION | Permissions | permission_code c80 !u; module c40 !; description c200
APP_ROLE_PERMISSION | Role permissions | app_role_id >APP_ROLE~; app_permission_id >APP_PERMISSION | pk=app_role_id,app_permission_id
EMPLOYEE | Bank employees | employee_no c20 !u; full_name n200 !; email c200 u; branch_id >BRANCH?; manager_employee_id >EMPLOYEE?; designation c100; joined_on d; employee_status st:ACTIVE/ON_LEAVE/RESIGNED/TERMINATED; salary_band c5
EMPLOYEE_BRANCH | Employee branch assignments | employee_id >EMPLOYEE~; branch_id >BRANCH; assigned_from d !; assigned_to d | pk=employee_id,branch_id,assigned_from
APP_USER | Application users | username c30 !u; employee_id >EMPLOYEE?; customer_id >CUSTOMER?; password_hash raw64 !; password_salt raw16 !; mfa_enabled flag d='Y'; user_status st:ACTIVE/LOCKED/DISABLED/EXPIRED; last_login_ts tstz; failed_attempts int d=0
APP_USER_ROLE | User roles | app_user_id >APP_USER~; app_role_id >APP_ROLE; granted_on d !; granted_by c30 | pk=app_user_id,app_role_id
USER_SESSION | User sessions | app_user_id >APP_USER~; session_token raw32 !u; channel_id >CHANNEL; ip_address c45; user_agent c400; started_ts tstz !; ended_ts tstz; idle_timeout ids
LOGIN_ATTEMPT | Login attempts | username c30 !; attempted_ts tstz !; ip_address c45; succeeded flag !; failure_reason c100; geo_point geo
DEVICE_REGISTRATION | Registered devices | app_user_id >APP_USER~; device_fingerprint raw32 !; device_name c100; os_name c40; push_token c400; registered_ts tstz; is_trusted flag
OTP_REQUEST | One-time passwords | app_user_id >APP_USER~; otp_hash raw32 !; purpose st:LOGIN/TXN/PROFILE/RESET; created_ts tstz !; expires_ts tstz !; attempts int d=0; consumed flag
API_CLIENT | API clients | client_id c64 !u; client_name c200 !; client_secret_hash raw64; scopes c1000; rate_limit_per_min int; client_status st:ACTIVE/SUSPENDED/REVOKED; certificate clob
MAKER_CHECKER_QUEUE | Four-eyes approvals | entity_name c60 !; entity_pk c100 !; operation st:CREATE/UPDATE/DELETE; payload json !; maker c30 !; made_ts tstz !; checker c30; checked_ts tstz; mc_status st:PENDING/APPROVED/REJECTED
APPROVAL_WORKFLOW | Workflow definitions | workflow_code c40 !u; workflow_name c200 !; entity_name c60; workflow_def xml
WORKFLOW_STEP | Workflow steps | approval_workflow_id >APPROVAL_WORKFLOW~; step_seq int !; step_name c100 !; approver_role_id >APP_ROLE; sla ids; amount_threshold amt0
NOTIFICATION_TEMPLATE | Notification templates | template_code c40 !u; channel st:SMS/EMAIL/PUSH/WHATSAPP; language_id >LANGUAGE; subject n200; body_template nclob !
NOTIFICATION | Sent notifications | customer_id >CUSTOMER; notification_template_id >NOTIFICATION_TEMPLATE; recipient c200 !; rendered_body nclob; sent_ts tstz; delivery_status st:QUEUED/SENT/DELIVERED/FAILED; provider_ref c60
CUSTOMER_COMPLAINT | Complaints | complaint_no c30 !u; customer_id >CUSTOMER; channel_id >CHANNEL; category c60 !; description clob !; complaint_status st:OPEN/IN_PROGRESS/RESOLVED/CLOSED/ESCALATED; opened_ts tstz !; resolved_ts tstz; tat ids; compensation amt0
SERVICE_REQUEST | Service requests | request_no c30 !u; customer_id >CUSTOMER; request_type c60 !; request_payload json; sr_status st:OPEN/IN_PROGRESS/DONE/REJECTED; requested_ts tstz !; fulfilled_ts tstz
# ---------------------------------------------------------------- audit / risk / reporting
DATA_CHANGE_LOG | Row-change capture for sensitive tables | table_name c128 !; operation ch1 !; pk_value c200 !; old_values json; new_values json; changed_by c30 d=USER; changed_ts tstz d=SYSTIMESTAMP; client_info c200
ERROR_LOG | Application error log | error_ts tstz d=SYSTIMESTAMP; error_code int; error_message c4000; error_stack clob; backtrace clob; module c100; context_info json
BATCH_JOB_RUN | Batch job runs | job_name c128 !; started_ts tstz !; finished_ts tstz; run_status st:RUNNING/SUCCESS/FAILED; rows_processed int; run_log clob
REGULATORY_REPORT | Regulatory returns | report_code c30 !; reporting_date d !; report_xml xml; report_csv clob; submitted_ts tstz; report_status st:DRAFT/VALIDATED/SUBMITTED/ACCEPTED/REJECTED; checksum raw32
RISK_RATING_MODEL | Risk-rating models | model_code c30 !u; model_name c200 !; model_version c10 !; model_params json; model_binary blob; approved_on d; is_champion flag
RISK_SCORE | Model scores | risk_rating_model_id >RISK_RATING_MODEL; customer_id >CUSTOMER; scored_ts tstz !; score_value bd !; probability bf; score_explain json
CAPITAL_ADEQUACY | Capital adequacy (Basel) | reporting_date d !u; cet1_capital amt; tier1_capital amt; total_capital amt; rwa_credit amt; rwa_market amt; rwa_operational amt; car_pct pct
ALM_BUCKET | ALM time buckets | bucket_code c10 !u; bucket_label c40 !; from_days int !; to_days int
LIQUIDITY_GAP | Structural liquidity gap | alm_bucket_id >ALM_BUCKET; reporting_date d !; currency_id >CURRENCY; inflows amt; outflows amt; gap amt; cumulative_gap amt
MIS_DAILY_SNAPSHOT | Daily MIS snapshot | business_date d !; branch_id >BRANCH; product_id >PRODUCT; account_count int; total_balance amt; new_accounts int; closed_accounts int | pk=business_date,branch_id,product_id
DOCUMENT_ARCHIVE | Archived documents (external files) | archive_ref c40 !u; customer_id >CUSTOMER?; file_locator bfile; archived_on d; retention_until d; checksum raw32; storage_class st:HOT/WARM/COLD
"""

# ---------------------------------------------------------------- tables defined by hand (sql/04_special_tables.sql)
# They are partitioned, IOT, clustered, object or external tables; the
# generated tables only need their key column names to point foreign keys at.
SPECIAL_TABLES = {
    "TXN_HEADER", "TXN_LEG", "ACCOUNT_BALANCE_HIST", "INTEREST_ACCRUAL",
    "CARD_AUTHORIZATION", "AUDIT_LOG", "API_CALL_LOG", "EXCHANGE_RATE",
}

TYPE_MAP = {
    "int": "NUMBER(10)", "num": "NUMBER", "amt": "NUMBER(20,4)", "amt0": "NUMBER(20,4)",
    "rate": "NUMBER(12,8)", "pct": "NUMBER(7,4)", "qty": "NUMBER(18,6)", "yr": "NUMBER(4)",
    "flag": "CHAR(1)", "d": "DATE", "ts": "TIMESTAMP(6)", "tstz": "TIMESTAMP(6) WITH TIME ZONE",
    "tsl": "TIMESTAMP(6) WITH LOCAL TIME ZONE", "iym": "INTERVAL YEAR(3) TO MONTH",
    "ids": "INTERVAL DAY(5) TO SECOND(6)", "clob": "CLOB", "nclob": "NCLOB", "blob": "BLOB",
    "bfile": "BFILE", "json": "CLOB", "jsonv": "VARCHAR2(4000)", "xml": "XMLTYPE",
    "bf": "BINARY_FLOAT", "bd": "BINARY_DOUBLE", "flt": "FLOAT(126)", "rid": "ROWID",
    "urid": "UROWID", "geo": "MDSYS.SDO_GEOMETRY", "addr": "ADDRESS_T", "phones": "PHONE_LIST_T",
    "money": "MONEY_T",
}


class Col:
    def __init__(self, name, sqltype, notnull=False, unique=False, default=None, check=None,
                 fk=None, fk_cascade=False, kind=""):
        self.name, self.sqltype, self.notnull, self.unique = name, sqltype, notnull, unique
        self.default, self.check, self.fk, self.fk_cascade, self.kind = default, check, fk, fk_cascade, kind


class Table:
    def __init__(self, name, comment, cols, pk, domain, idx):
        self.name, self.comment, self.cols, self.pk, self.domain, self.idx = name, comment, cols, pk, domain, idx

    @property
    def surrogate(self):
        return self.pk == [f"{self.name.lower()}_id"]

    @property
    def pk_style(self):
        """sequence + trigger, sequence DEFAULT, or identity — rotated by position."""
        return ("trigger", "default", "identity")[self.idx % 3] if self.surrogate else "natural"


def parse_col(tok: str) -> Col:
    parts = tok.split()
    name, t, flags = parts[0], parts[1], parts[2:]
    fl = "".join(f for f in flags if not f.startswith("d="))
    notnull, unique, default, check, fk, cascade, kind = "!" in fl, "u" in fl, None, None, None, False, t
    for f in flags:
        if f.startswith("d="):
            default = f[2:]
    m = re.fullmatch(r"(c|n|ch|raw)(\d+)", t)
    if t.startswith(">"):
        ref = t[1:]
        if ref.endswith("?"):
            ref = ref[:-1]
        else:
            notnull = True
        if ref.endswith("~"):
            ref, cascade, notnull = ref[:-1], True, True
        fk, sqltype, kind = ref, "NUMBER(18)", "fk"
    elif m:
        sqltype = {"c": "VARCHAR2({} CHAR)", "n": "NVARCHAR2({})", "ch": "CHAR({})", "raw": "RAW({})"}[m.group(1)].format(m.group(2))
        kind = m.group(1)
    elif t.startswith("st:"):
        vals = t[3:].split("/")
        sqltype = f"VARCHAR2({max(len(v) for v in vals) + 2})"
        check = f"{name} IN ({', '.join(repr(v) for v in vals)})"
        kind = "st"
    else:
        sqltype = TYPE_MAP[t]
    if t == "flag":
        check = f"{name} IN ('Y','N')"
        default = default or "'N'"
    elif t == "amt0":
        check = f"{name} >= 0"
    elif t == "pct":
        check = f"{name} BETWEEN 0 AND 100"
    elif t in ("json", "jsonv"):
        check = f"{name} IS JSON"
    return Col(name, sqltype, notnull, unique, default, check, fk, cascade, kind)


def parse() -> list[Table]:
    tables, domain = [], ""
    for line in SPEC.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            domain = line.strip("# -")
            continue
        fields = [f.strip() for f in line.split("|")]
        name, comment, cols = fields[0], fields[1], [parse_col(c.strip()) for c in fields[2].split(";") if c.strip()]
        pk = [f"{name.lower()}_id"]
        if len(fields) > 3 and fields[3].startswith("pk="):
            pk = fields[3][3:].split(",")
        tables.append(Table(name, comment, cols, pk, domain, len(tables)))
    return tables


def short(name: str, limit: int = 128) -> str:
    return name if len(name) <= limit else name[:limit]


def emit(tables: list[Table]) -> None:
    names = {t.name for t in tables} | SPECIAL_TABLES
    for t in tables:
        for c in t.cols:
            if c.fk and c.fk not in names:
                raise SystemExit(f"{t.name}.{c.name}: unknown FK target {c.fk}")

    ddl, cons, idx, seq, trg, cmt = [], [], [], [], [], []
    for t in tables:
        tl = t.name.lower()
        lines = []
        if t.surrogate:
            pkcol = t.pk[0]
            if t.pk_style == "identity":
                lines.append(f"  {pkcol} NUMBER(18) GENERATED BY DEFAULT ON NULL AS IDENTITY (START WITH 1000 CACHE 50) NOT NULL")
            elif t.pk_style == "default":
                seq.append(f"CREATE SEQUENCE seq_{tl} START WITH 1000 INCREMENT BY 1 CACHE 100 NOCYCLE;")
                lines.append(f"  {pkcol} NUMBER(18) DEFAULT seq_{tl}.NEXTVAL NOT NULL")
            else:
                seq.append(f"CREATE SEQUENCE seq_{tl} START WITH 1000 INCREMENT BY 1 CACHE 20 NOCYCLE ORDER;")
                lines.append(f"  {pkcol} NUMBER(18) NOT NULL")
                trg.append(
                    f"CREATE OR REPLACE TRIGGER trg_{tl}_bi\n  BEFORE INSERT ON {tl}\n  FOR EACH ROW\n"
                    f"BEGIN\n  IF :NEW.{pkcol} IS NULL THEN\n    :NEW.{pkcol} := seq_{tl}.NEXTVAL;\n  END IF;\n"
                    f"END;\n/")
        for c in t.cols:
            parts = [f"  {c.name} {c.sqltype}"]
            if c.default:
                parts.append(f"DEFAULT {c.default}")
            if c.notnull or c.name in t.pk:
                parts.append("NOT NULL")
            lines.append(" ".join(parts))
        lines += ["  created_by VARCHAR2(30 CHAR) DEFAULT USER NOT NULL",
                  "  created_at TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL",
                  "  updated_by VARCHAR2(30 CHAR)",
                  "  updated_at TIMESTAMP(6)",
                  "  row_version NUMBER(10) DEFAULT 0 NOT NULL"]
        lines.append(f"  CONSTRAINT pk_{tl} PRIMARY KEY ({', '.join(t.pk)})")
        for c in t.cols:
            if c.unique:
                lines.append(f"  CONSTRAINT {short('uk_' + tl + '_' + c.name)} UNIQUE ({c.name})")
            if c.check:
                lines.append(f"  CONSTRAINT {short('ck_' + tl + '_' + c.name)} CHECK ({c.check})")
        lob = [c for c in t.cols if c.sqltype in ("BLOB", "CLOB", "NCLOB")]
        tail = ""
        if lob:
            tail = "\n" + "\n".join(f"  LOB ({c.name}) STORE AS SECUREFILE ({'CACHE' if c.sqltype != 'BLOB' else 'NOCACHE'})"
                                    for c in lob[:2])
        ddl.append(f"CREATE TABLE {tl} (\n" + ",\n".join(lines) + f"\n){tail};")
        cmt.append(f"COMMENT ON TABLE {tl} IS '{t.comment.replace(chr(39), chr(39) * 2)} [{t.domain}]';")
        for c in t.cols:
            if c.kind in ("st", "fk", "flag") or c.name.endswith(("_no", "_ref", "_code")):
                what = {"st": "Status/category (see check constraint)", "fk": f"Reference to {(c.fk or '').lower()}",
                        "flag": "Y/N indicator"}.get(c.kind, "Business key")
                cmt.append(f"COMMENT ON COLUMN {tl}.{c.name} IS '{what}';")
        for c in t.cols:
            if not c.fk:
                continue
            ref = c.fk.lower()
            refpk = f"{ref}_id"
            deferrable = " DEFERRABLE INITIALLY DEFERRED" if c.fk == t.name else ""
            ondel = " ON DELETE CASCADE" if c.fk_cascade else (" ON DELETE SET NULL" if not c.notnull and c.fk != t.name else "")
            cons.append(f"ALTER TABLE {tl} ADD CONSTRAINT {short('fk_' + tl + '_' + c.name)} "
                        f"FOREIGN KEY ({c.name}) REFERENCES {ref} ({refpk}){ondel}{deferrable};")
            if c.name != t.pk[0] and not c.unique:
                idx.append(f"CREATE INDEX {short('ix_' + tl + '_' + c.name)} ON {tl} ({c.name});")
        for c in t.cols:
            if c.kind == "st" and t.idx % 4 == 0:
                idx.append(f"CREATE BITMAP INDEX {short('bx_' + tl + '_' + c.name)} ON {tl} ({c.name});")
            if c.kind in ("c", "n") and re.search(r"(name|_no)$", c.name) and not c.unique and t.idx % 3 == 1:
                idx.append(f"CREATE INDEX {short('fx_' + tl + '_' + c.name)} ON {tl} (UPPER({c.name}));")
        # row-version / audit-stamp trigger on two thirds of the tables
        if t.idx % 3 != 2:
            trg.append(
                f"CREATE OR REPLACE TRIGGER trg_{tl}_bu\n  BEFORE UPDATE ON {tl}\n  FOR EACH ROW\n"
                f"BEGIN\n  :NEW.updated_by := NVL(SYS_CONTEXT('BANK_CTX', 'APP_USER'), USER);\n"
                f"  :NEW.updated_at := SYSTIMESTAMP;\n  :NEW.row_version := NVL(:OLD.row_version, 0) + 1;\nEND;\n/")

    def write(fname, header, body):
        (SQL / fname).write_text(f"-- {header}\n-- GENERATED by demo/banking_core/build.py; do not edit.\n\n" + "\n\n".join(body) + "\n",
                                 encoding="utf-8")

    write("03_tables.sql", f"{len(tables)} generated tables", ddl)
    write("05_foreign_keys.sql", f"{len(cons)} foreign keys", cons)
    write("06_indexes.sql", f"{len(idx)} indexes", idx)
    write("02_sequences.sql", f"{len(seq)} sequences", seq)
    write("11_generated_triggers.sql", f"{len(trg)} key and audit-stamp triggers", trg)
    write("14_comments.sql", f"{len(cmt)} comments", cmt)
    print(f"tables {len(tables)} (+{len(SPECIAL_TABLES)} hand-written), fks {len(cons)}, indexes {len(idx)}, "
          f"sequences {len(seq)}, triggers {len(trg)}, comments {len(cmt)}")


if __name__ == "__main__":
    SQL.mkdir(exist_ok=True)
    emit(parse())
