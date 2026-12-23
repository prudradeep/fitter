{% if error_reason %}
**{{ error_reason }}**

{% endif %}
## Review Affected Population Groups

{% if visibility_notice %}
> {{ visibility_notice }}

{% endif %}
Affected population groups identified, with reflections on how the hazard affects each group:

{{ profiles }}

Choose **Confirm affected groups** if the groups and reflections look right, or type what to add, remove, or revise.

Examples:

- `Remove General Population`
- `Please leave tenants out of the list`
- `Elderly adults face higher heating costs that strain their fixed incomes`
- `Remove tenants and add households with utility arrears`
