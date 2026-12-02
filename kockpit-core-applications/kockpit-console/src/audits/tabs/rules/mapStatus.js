import { isError } from './rulesModel.js';

export const WARNING = 'WARNING';

export const isWarning = (status) => status === WARNING;
export const isMapError = (status) => isError(status) && !isWarning(status);

export const mapRuleFailed = (rule) => isMapError(rule.error) || rule.steps.some(step => isMapError(step.error));
export const mapRuleWarning = (rule) => isWarning(rule.error) || rule.steps.some(step => isWarning(step.error));
