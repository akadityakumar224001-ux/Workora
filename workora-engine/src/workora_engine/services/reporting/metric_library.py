"""Illustrative reusable metric library definitions for RBI-4 (DRAFT templates ONLY).

All entries are explicitly marked `is_illustrative_template=True` and `status=MetricStatus.DRAFT`.
They MUST be configured and approved per business before use in RBI-5 calculations.
"""

from __future__ import annotations

from workora_engine.services.reporting.metric_models import (
    AggregationMethod,
    CurrencyPolicyMode,
    MetricCategory,
    MetricCurrencySemantics,
    MetricDefinition,
    MetricDependencyRef,
    MetricId,
    MetricInputBinding,
    MetricPrecisionConfig,
    MetricStatus,
    SignConvention,
    TaxTreatment,
    ZeroDenominatorPolicy,
)
from workora_engine.services.reporting.modelling_models import AdditivityClass


def _tpl(
    name: str,
    display_name: str,
    category: MetricCategory,
    business_def: str,
    formula: str,
    agg: AggregationMethod,
    additivity: AdditivityClass,
    grain: str,
    bindings: tuple[MetricInputBinding, ...] = (),
    deps: tuple[MetricDependencyRef, ...] = (),
    is_currency: bool = False,
    is_pct: bool = False,
    sign: SignConvention = SignConvention.HIGHER_IS_BETTER,
    tax: TaxTreatment = TaxTreatment.NOT_APPLICABLE,
) -> MetricDefinition:
    cur = (
        MetricCurrencySemantics(
            mode=CurrencyPolicyMode.SOURCE_CURRENCY,
            tax_treatment=tax,
            sign_convention=sign,
        )
        if is_currency
        else MetricCurrencySemantics(mode=CurrencyPolicyMode.UNITLESS, sign_convention=sign)
    )
    return MetricDefinition(
        metric_id=MetricId.generate(),
        name=name,
        display_name=display_name,
        description=(
            f"Illustrative {category.value.lower()} KPI template — requires business approval."
        ),
        business_definition=business_def,
        category=category,
        formula_expression=formula,
        formula_version="1.0.0",
        input_bindings=bindings,
        aggregation_method=agg,
        additivity=additivity,
        calculation_grain=grain,
        currency_semantics=cur,
        zero_denominator_policy=ZeroDenominatorPolicy.PROPAGATE_NULL,
        precision=MetricPrecisionConfig(
            presentation_scale=4 if is_pct else 2, is_percentage=is_pct
        ),
        dependencies=deps,
        version="1.0.0",
        status=MetricStatus.DRAFT,
        is_illustrative_template=True,
    )


def build_illustrative_metric_library() -> tuple[MetricDefinition, ...]:
    """Return 26 illustrative DRAFT metric templates spanning 5 core domains (§16)."""
    return (
        # FINANCE (8)
        _tpl(
            "gross_revenue", "Gross Revenue", MetricCategory.FINANCIAL,
            "Total eligible sales value before discounts, returns, or tax (configure per firm).",
            "SUM(gross_amount)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "transaction",
            (MetricInputBinding("Sales Transactions", "gross_amount"),), is_currency=True,
            tax=TaxTreatment.TAX_EXCLUSIVE,
        ),
        _tpl(
            "net_revenue", "Net Revenue", MetricCategory.FINANCIAL,
            "Eligible sales revenue after configured deductions (discounts, returns, credits).",
            "SUM(net_amount)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "transaction",
            (MetricInputBinding("Sales Transactions", "net_amount"),), is_currency=True,
            tax=TaxTreatment.TAX_EXCLUSIVE,
        ),
        _tpl(
            "cost_of_goods_sold", "Cost of Goods Sold", MetricCategory.FINANCIAL,
            "Direct cost attributable to eligible goods or services sold.",
            "SUM(cogs_amount)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "transaction",
            (MetricInputBinding("Sales Transactions", "cogs_amount"),), is_currency=True,
            sign=SignConvention.LOWER_IS_BETTER,
        ),
        _tpl(
            "gross_profit", "Gross Profit", MetricCategory.FINANCIAL,
            "Net Revenue minus Cost of Goods Sold.",
            'METRIC("net_revenue", "1.0.0") - METRIC("cost_of_goods_sold", "1.0.0")',
            AggregationMethod.DERIVED_METRIC, AdditivityClass.ADDITIVE, "period",
            deps=(
                MetricDependencyRef("net_revenue", "1.0.0"),
                MetricDependencyRef("cost_of_goods_sold", "1.0.0"),
            ),
            is_currency=True,
        ),
        _tpl(
            "gross_margin_pct", "Gross Margin %", MetricCategory.FINANCIAL,
            "Gross Profit divided by Net Revenue (multiplied by 100 for display).",
            '(METRIC("gross_profit", "1.0.0") / METRIC("net_revenue", "1.0.0")) * 100',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "period",
            deps=(
                MetricDependencyRef("gross_profit", "1.0.0"),
                MetricDependencyRef("net_revenue", "1.0.0"),
            ),
            is_pct=True,
        ),
        _tpl(
            "operating_expenses", "Operating Expenses", MetricCategory.FINANCIAL,
            "Eligible operating expenses recorded within the reporting period.",
            "SUM(expense_amount)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "transaction",
            (MetricInputBinding("Expense Records", "expense_amount"),), is_currency=True,
            sign=SignConvention.LOWER_IS_BETTER,
        ),
        _tpl(
            "net_profit", "Net Profit", MetricCategory.FINANCIAL,
            "Gross Profit minus Operating Expenses (illustrative operating proxy).",
            'METRIC("gross_profit", "1.0.0") - METRIC("operating_expenses", "1.0.0")',
            AggregationMethod.DERIVED_METRIC, AdditivityClass.ADDITIVE, "period",
            deps=(
                MetricDependencyRef("gross_profit", "1.0.0"),
                MetricDependencyRef("operating_expenses", "1.0.0"),
            ),
            is_currency=True,
        ),
        _tpl(
            "outstanding_receivables", "Outstanding Receivables", MetricCategory.FINANCIAL,
            "Unsettled receivable balance as of reporting snapshot date.",
            "SUM(open_balance)", AggregationMethod.SUM, AdditivityClass.SEMI_ADDITIVE, "invoice",
            (MetricInputBinding("Invoices", "open_balance"),), is_currency=True,
            sign=SignConvention.LOWER_IS_BETTER,
        ),
        # SALES (6)
        _tpl(
            "total_orders", "Total Orders", MetricCategory.SALES,
            "Distinct eligible order identifiers (prevents double-counting order lines).",
            "COUNT_DISTINCT(order_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "order",
            (MetricInputBinding("Sales Transactions", "order_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "units_sold", "Units Sold", MetricCategory.SALES,
            "Sum of eligible item quantities sold.",
            "SUM(quantity)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "order_line",
            (MetricInputBinding("Sales Transactions", "quantity"),),
        ),
        _tpl(
            "average_order_value", "Average Order Value", MetricCategory.SALES,
            "Eligible Net Revenue divided by distinct eligible Order count.",
            'METRIC("net_revenue", "1.0.0") / METRIC("total_orders", "1.0.0")',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "order",
            deps=(
                MetricDependencyRef("net_revenue", "1.0.0"),
                MetricDependencyRef("total_orders", "1.0.0"),
            ),
            is_currency=True,
        ),
        _tpl(
            "sales_growth_pct", "Sales Growth %", MetricCategory.SALES,
            "Period-over-period Net Revenue growth rate (prior basis handled in RBI-5).",
            '(METRIC("net_revenue", "1.0.0") - METRIC("net_revenue", "1.0.0")) '
            '/ METRIC("net_revenue", "1.0.0")',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "period",
            deps=(MetricDependencyRef("net_revenue", "1.0.0"),), is_pct=True,
        ),
        _tpl(
            "return_rate_pct", "Return Rate %", MetricCategory.SALES,
            "Returned order count divided by total eligible order count.",
            "(COUNT_DISTINCT(returned_order_id) / COUNT_DISTINCT(order_id)) * 100",
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "order",
            (
                MetricInputBinding("Returns", "returned_order_id", role="IDENTIFIER"),
                MetricInputBinding("Sales Transactions", "order_id", role="IDENTIFIER"),
            ),
            is_pct=True, sign=SignConvention.LOWER_IS_BETTER,
        ),
        _tpl(
            "sales_by_product", "Sales by Product", MetricCategory.SALES,
            "Net sales amount grouped by product identifier.",
            "SUM(net_amount)", AggregationMethod.SUM, AdditivityClass.ADDITIVE, "order_line",
            (MetricInputBinding("Sales Transactions", "net_amount"),), is_currency=True,
        ),
        # CUSTOMER (4)
        _tpl(
            "total_customers", "Total Customers", MetricCategory.CUSTOMER,
            "Distinct active customer identifiers.",
            "COUNT_DISTINCT(customer_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "customer",
            (MetricInputBinding("Customer Master", "customer_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "new_customers", "New Customers", MetricCategory.CUSTOMER,
            "Distinct customers with first transaction inside the reporting period.",
            "COUNT_DISTINCT(new_customer_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "customer",
            (MetricInputBinding("Sales Transactions", "new_customer_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "returning_customers", "Returning Customers", MetricCategory.CUSTOMER,
            "Distinct customers active in both prior and current reporting periods.",
            "COUNT_DISTINCT(returning_customer_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "customer",
            (MetricInputBinding("Sales Transactions", "returning_customer_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "customer_retention_rate_pct", "Customer Retention Rate %", MetricCategory.CUSTOMER,
            "Returning customers divided by prior-period active customer base.",
            '(METRIC("returning_customers", "1.0.0") / METRIC("total_customers", "1.0.0")) * 100',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "period",
            deps=(
                MetricDependencyRef("returning_customers", "1.0.0"),
                MetricDependencyRef("total_customers", "1.0.0"),
            ),
            is_pct=True,
        ),
        # OPERATIONS (4)
        _tpl(
            "total_tasks", "Total Tasks", MetricCategory.OPERATIONAL,
            "Count of eligible operational tasks created in the period.",
            "COUNT_DISTINCT(task_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "task",
            (MetricInputBinding("Operations Tasks", "task_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "completed_tasks", "Completed Tasks", MetricCategory.OPERATIONAL,
            "Count of eligible tasks reaching completed status.",
            "COUNT_DISTINCT(completed_task_id)", AggregationMethod.COUNT_DISTINCT,
            AdditivityClass.NON_ADDITIVE, "task",
            (MetricInputBinding("Operations Tasks", "completed_task_id", role="IDENTIFIER"),),
        ),
        _tpl(
            "task_completion_rate_pct", "Task Completion Rate %", MetricCategory.OPERATIONAL,
            "Completed tasks divided by total eligible tasks.",
            '(METRIC("completed_tasks", "1.0.0") / METRIC("total_tasks", "1.0.0")) * 100',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "period",
            deps=(
                MetricDependencyRef("completed_tasks", "1.0.0"),
                MetricDependencyRef("total_tasks", "1.0.0"),
            ),
            is_pct=True,
        ),
        _tpl(
            "avg_processing_time_hours",
            "Average Processing Time (Hours)",
            MetricCategory.OPERATIONAL,
            "Average elapsed processing hours across completed tasks.",
            "AVG(processing_hours)",
            AggregationMethod.AVERAGE,
            AdditivityClass.NON_ADDITIVE,
            "task",
            (MetricInputBinding("Operations Tasks", "processing_hours"),),
            sign=SignConvention.LOWER_IS_BETTER,
        ),
        # INVENTORY (4)
        _tpl(
            "stock_quantity", "Stock Quantity", MetricCategory.INVENTORY,
            "Point-in-time units on hand (SEMI_ADDITIVE: never sum across months).",
            "SUM(qty_on_hand)", AggregationMethod.SUM, AdditivityClass.SEMI_ADDITIVE,
            "product_warehouse_date",
            (MetricInputBinding("Inventory Snapshot", "qty_on_hand"),),
        ),
        _tpl(
            "inventory_value", "Inventory Value", MetricCategory.INVENTORY,
            "Point-in-time stock valuation (SEMI_ADDITIVE: never sum across months).",
            "SUM(stock_value)", AggregationMethod.SUM, AdditivityClass.SEMI_ADDITIVE,
            "product_warehouse_date",
            (MetricInputBinding("Inventory Snapshot", "stock_value"),), is_currency=True,
        ),
        _tpl(
            "stockout_rate_pct", "Stockout Rate %", MetricCategory.INVENTORY,
            "Share of SKU-location snapshots with zero or negative available quantity.",
            "(COUNT(stockout_flag) / COUNT(sku_location_id)) * 100",
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "product_warehouse_date",
            (
                MetricInputBinding("Inventory Snapshot", "stockout_flag"),
                MetricInputBinding("Inventory Snapshot", "sku_location_id", role="IDENTIFIER"),
            ),
            is_pct=True, sign=SignConvention.LOWER_IS_BETTER,
        ),
        _tpl(
            "inventory_turnover", "Inventory Turnover", MetricCategory.INVENTORY,
            "Cost of Goods Sold divided by average period Inventory Value.",
            'METRIC("cost_of_goods_sold", "1.0.0") / METRIC("inventory_value", "1.0.0")',
            AggregationMethod.RATIO, AdditivityClass.NON_ADDITIVE, "period",
            deps=(
                MetricDependencyRef("cost_of_goods_sold", "1.0.0"),
                MetricDependencyRef("inventory_value", "1.0.0"),
            ),
        ),
    )
