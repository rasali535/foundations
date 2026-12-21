import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { api } from '../AdminAuthContext';
import {
  Receipt,
  ArrowLeft,
  Calendar,
  Building2,
  AlertCircle,
  CheckCircle2,
  FileText,
  Calculator,
  RefreshCw
} from 'lucide-react';

const AdminInvoiceCreate = () => {
  const navigate = useNavigate();
  const [organisations, setOrganisations] = useState([]);
  const [privateClients, setPrivateClients] = useState([]);
  const [privateClientSearch, setPrivateClientSearch] = useState('');
  const [includedClientSearch, setIncludedClientSearch] = useState('');
  const [payerType, setPayerType] = useState('organisation');
  const [clientId, setClientId] = useState('');
  const [includedClientIds, setIncludedClientIds] = useState([]);
  const [statementData, setStatementData] = useState(null);
  const [statementLoading, setStatementLoading] = useState(false);
  const [sessionPaymentSaving, setSessionPaymentSaving] = useState('');
  const [loadingOrgs, setLoadingOrgs] = useState(true);
  const [loadingPrivateClients, setLoadingPrivateClients] = useState(true);
  const [privateClientsError, setPrivateClientsError] = useState('');

  // Form State
  const [organisationId, setOrganisationId] = useState('');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [dueDate, setDueDate] = useState('');
  const [purchaseOrderReference, setPurchaseOrderReference] = useState('');
  const [billingContactName, setBillingContactName] = useState('');
  const [billingEmail, setBillingEmail] = useState('');
  const [billingPhone, setBillingPhone] = useState('');
  const [billingAddress, setBillingAddress] = useState('');
  const [invoiceNotes, setInvoiceNotes] = useState('');

  // Preview State
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState(null);
  const [privateRateOverrides, setPrivateRateOverrides] = useState({});
  const [previewError, setPreviewError] = useState('');

  // Generation State
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState('');

  useEffect(() => {
    let cancelled = false;

    const fetchOrgs = async () => {
      try {
        const res = await api.get('/admin-ops/organisations');
        if (!cancelled) setOrganisations(Array.isArray(res.data) ? res.data : []);
      } catch (err) {
        console.error('Failed to load organisations:', err);
      } finally {
        if (!cancelled) setLoadingOrgs(false);
      }
    };

    // Load CRM payers independently. A failure in the organisation endpoint
    // must never prevent private billing contacts from loading.
    const fetchPrivateClients = async () => {
      try {
        const firstPage = await api.get('/crm/clients', { params: { page: 1, limit: 100 } });
        const pageData = firstPage.data || {};
        const clients = [...(Array.isArray(pageData.clients) ? pageData.clients : [])];
        const totalPages = Math.max(1, Number(pageData.total_pages || 1));
        if (totalPages > 1) {
          const remainingPages = await Promise.all(
            Array.from({ length: totalPages - 1 }, (_, index) =>
              api.get('/crm/clients', { params: { page: index + 2, limit: 100 } })
            )
          );
          remainingPages.forEach(response => {
            if (Array.isArray(response.data?.clients)) clients.push(...response.data.clients);
          });
        }

        if (!cancelled) {
          setPrivateClients(clients.filter(c => !c.organisation_id));
          setPrivateClientsError('');
        }
      } catch (err) {
        console.error('Failed to load private CRM payers:', err);
        if (!cancelled) {
          setPrivateClients([]);
          setPrivateClientsError(
            err.response?.data?.detail ||
            err.message ||
            'Unable to load CRM payers. Check CRM access and try again.'
          );
        }
      } finally {
        if (!cancelled) setLoadingPrivateClients(false);
      }
    };

    fetchOrgs();
    fetchPrivateClients();

    // Default dates: current month
    const now = new Date();
    const year = now.getFullYear();
    const month = String(now.getMonth() + 1).padStart(2, '0');
    const lastDay = new Date(year, now.getMonth() + 1, 0).getDate();
    setStartDate(`${year}-${month}-01`);
    setEndDate(`${year}-${month}-${String(lastDay).padStart(2, '0')}`);

    return () => { cancelled = true; };
  }, []);

  const handlePreview = async () => {
    if ((payerType === 'organisation' ? !organisationId : !clientId) || !startDate || !endDate || endDate < startDate) {
      setPreviewError('Please select an organisation and valid date range.');
      return;
    }
    setPreviewError('');
    setPreviewLoading(true);
    setPreviewData(null);
    try {
      const previewParams = new URLSearchParams({
        ...(payerType === 'organisation' ? { organisation_id: organisationId } : { client_id: clientId }),
        billing_period_start: startDate,
        billing_period_end: endDate
      });
      if (payerType === 'private_client') {
        [...new Set([clientId, ...includedClientIds])].forEach(id => previewParams.append('included_client_ids', id));
      }
      const res = await api.get(`/invoices/preview?${previewParams.toString()}`);
      setPreviewData(res.data);
      setPrivateRateOverrides({});
    } catch (err) {
      setPreviewError(err.response?.data?.detail || 'Failed to preview invoice.');
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleGenerateInvoice = async () => {
    if ((payerType === 'organisation' ? !organisationId : !clientId) || !startDate || !endDate || endDate < startDate) return;
    setCreating(true);
    setCreateError('');
    try {
      const payload = {
        ...(payerType === 'organisation' ? { organisation_id: organisationId } : { client_id: clientId }),
        billing_period_start: startDate,
        billing_period_end: endDate,
        due_date: dueDate || undefined,
        purchase_order_reference: purchaseOrderReference || undefined,
        billing_contact_name: billingContactName || undefined,
        billing_email: billingEmail || undefined,
        billing_phone: billingPhone || undefined,
        billing_address: billingAddress || undefined,
        invoice_notes: invoiceNotes || undefined,
        ...(payerType === 'private_client' ? { included_client_ids: includedClientIds } : {}),
        ...(payerType === 'private_client' && Object.entries(privateRateOverrides).some(([_, value]) => value !== '' && Number.isFinite(Number(value))) ? { custom_rates: Object.fromEntries(Object.entries(privateRateOverrides).filter(([_, value]) => value !== '' && Number.isFinite(Number(value))).map(([key, value]) => [key, Number(value)])) } : {})
      };
      const res = await api.post('/invoices', payload);
      const newInvoice = res.data.invoice;
      navigate(`/admin/invoices/${newInvoice.id}`);
    } catch (err) {
      setCreateError(err.response?.data?.detail || 'Failed to generate draft invoice.');
      setCreating(false);
    }
  };

  const handleRecordSessionPayment = async (event, session) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const markPaid = form.get('mark_paid') === 'on';
    const negotiatedRate = Number(form.get('negotiated_rate'));
    const amountPaid = Number(form.get('amount_paid') || 0);
    if (!Number.isFinite(negotiatedRate) || negotiatedRate < 0 || (!markPaid && (!Number.isFinite(amountPaid) || amountPaid <= 0))) {
      setPreviewError('Enter a valid negotiated rate and payment amount, or select Paid in full.');
      return;
    }
    setSessionPaymentSaving(session.booking_id);
    setPreviewError('');
    try {
      await api.post('/invoices/private-session-payment', {
        payer_client_id: clientId,
        booking_id: session.booking_id,
        negotiated_rate: negotiatedRate,
        amount_paid: amountPaid,
        mark_paid: markPaid,
        payment_date: form.get('payment_date') || undefined,
        reference: form.get('reference') || undefined,
        notes: form.get('notes') || undefined
      });
      await handleGenerateStatement();
    } catch (err) {
      setPreviewError(err.response?.data?.detail || 'Could not record session payment.');
    } finally {
      setSessionPaymentSaving('');
    }
  };

  const handleGenerateStatement = async () => {
    if (!clientId || !startDate || !endDate) return;
    setStatementLoading(true);
    setStatementData(null);
    try {
      const params = new URLSearchParams({ client_id: clientId, billing_period_start: startDate, billing_period_end: endDate });
      [...new Set([clientId, ...includedClientIds])].forEach(id => params.append('included_client_ids', id));
      const res = await api.get(`/invoices/private-statement?${params.toString()}`);
      setStatementData(res.data);
    } catch (err) {
      setPreviewError(err.response?.data?.detail || 'Failed to generate client statement.');
    } finally {
      setStatementLoading(false);
    }
  };

  const eligiblePrivatePayers = privateClients.filter(c =>
    !c.is_minor &&
    c.record_role !== 'guardian_only' &&
    (!c.billing_client_id || c.billing_client_id === c.id)
  );

  const filteredPrivateClients = eligiblePrivatePayers.filter(c => {
    const term = privateClientSearch.trim().toLowerCase();
    if (!term) return true;
    const normalizedTerm = term.replace(/\\s+/g, ' ');
    const firstName = String(c.first_name || '').trim();
    const lastName = String(c.last_name || '').trim();
    const fullName = `${firstName} ${lastName}`.trim().toLowerCase().replace(/\\s+/g, ' ');
    const reversedName = `${lastName} ${firstName}`.trim().toLowerCase().replace(/\\s+/g, ' ');
    return [fullName, reversedName, c.first_name, c.last_name, c.email, c.client_number]
      .some(value => String(value || '').toLowerCase().replace(/\\s+/g, ' ').includes(normalizedTerm));
  });

  const selectedOrgObj = organisations.find(o => o.id === organisationId);
  const displayedPreview = previewData && payerType === 'private_client' ? (() => {
    const items = previewData.items.map(item => {
      const raw = privateRateOverrides[item.session_type];
      const unit_price = raw === undefined || raw === '' ? item.unit_price : Number(raw);
      return { ...item, unit_price, line_total: item.quantity * unit_price };
    });
    const total = items.reduce((sum, item) => sum + item.line_total, 0);
    return { ...previewData, items, subtotal: total, total };
  })() : previewData;

  return (
    <div className="p-6 max-w-4xl mx-auto space-y-6">
      {/* Back link & Title */}
      <div className="flex items-center gap-3">
        <button
          onClick={() => navigate('/admin/invoices')}
          className="p-2 text-slate-400 hover:text-slate-700 hover:bg-slate-100 rounded-lg transition-colors"
        >
          <ArrowLeft className="w-5 h-5" />
        </button>
        <div>
          <h1 className="text-2xl font-bold text-slate-900 flex items-center gap-2">
            <Receipt className="w-6 h-6 text-emerald-600" />
            Generate {payerType === 'organisation' ? 'Corporate' : 'Private Individual'} Invoice
          </h1>
          <p className="text-sm text-slate-600">
            Preview and generate an aggregate invoice from completed sessions and billable late cancellations.
          </p>
        </div>
      </div>

      {/* Scope Parameters Form */}
      <div className="bg-white p-6 rounded-xl border border-slate-200 shadow-sm space-y-5">
        <h2 className="text-base font-semibold text-slate-900 flex items-center gap-2">
          <Calendar className="w-4 h-4 text-emerald-600" />
          1. Choose payer and clients
        </h2>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div className="sm:col-span-2">
            <label className="block text-xs font-semibold text-slate-700 uppercase tracking-wider mb-2">Billing category</label>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <button type="button" onClick={() => { setPayerType('organisation'); setOrganisationId(''); setClientId(''); setIncludedClientIds([]); setPreviewData(null); setStatementData(null); }} className={'rounded-xl border-2 p-4 text-left transition-colors ' + (payerType === 'organisation' ? 'border-emerald-600 bg-emerald-50' : 'border-slate-200 hover:border-slate-300')}>
                <span className="block text-sm font-semibold text-slate-900">Corporate billing</span>
                <span className="block text-xs text-slate-500 mt-1">Invoice an organisation</span>
              </button>
              <button type="button" onClick={() => { setPayerType('private_client'); setOrganisationId(''); setClientId(''); setIncludedClientIds([]); setPreviewData(null); setStatementData(null); }} className={'rounded-xl border-2 p-4 text-left transition-colors ' + (payerType === 'private_client' ? 'border-emerald-600 bg-emerald-50' : 'border-slate-200 hover:border-slate-300')}>
                <span className="block text-sm font-semibold text-slate-900">Private billing</span>
                <span className="block text-xs text-slate-500 mt-1">Choose a payer and add clients</span>
              </button>
            </div>
          </div>
          <div className={payerType === 'organisation' ? 'sm:col-span-2' : 'hidden'}>
            <label className="block text-xs font-semibold text-slate-700 uppercase tracking-wider mb-1.5">
              Target Organisation *
            </label>
            <select
              value={organisationId}
              onChange={(e) => {
                const nextId = e.target.value;
                setOrganisationId(nextId);
                setPreviewData(null);
                const org = organisations.find(item => item.id === nextId);
                setPurchaseOrderReference(org?.purchase_order_reference || '');
                setBillingContactName(org?.billing_contact_name || org?.contact_person || '');
                setBillingEmail(org?.billing_email || org?.contact_email || '');
                setBillingPhone(org?.billing_phone || org?.contact_phone || '');
                setBillingAddress(org?.billing_address || '');
                setInvoiceNotes(org?.invoice_notes || '');
                if (org?.payment_terms_days != null) {
                  const due = new Date();
                  due.setDate(due.getDate() + Number(org.payment_terms_days || 0));
                  setDueDate(due.toISOString().slice(0, 10));
                }
              }}
              disabled={loadingOrgs}
              className="w-full px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm bg-white focus:outline-none focus:ring-2 focus:ring-emerald-500"
            >
              <option value="">-- Select Corporate Organisation --</option>
              {organisations.map((org) => (
                <option key={org.id} value={org.id}>
                  {org.name} ({org.code})
                </option>
              ))}
            </select>
          </div>
          <div className={payerType === 'private_client' ? 'sm:col-span-2 rounded-xl border border-slate-200 bg-slate-50 p-4 space-y-4' : 'hidden'}>
            <div>
              <p className="text-sm font-semibold text-slate-900">Step 1 — Select the payer</p>
              <p className="text-xs text-slate-500 mt-1">Choose the person who will receive and pay the invoice or statement.</p>
              <input type="search" value={privateClientSearch} onChange={e => setPrivateClientSearch(e.target.value)} placeholder="Search payer by name, email or client number" disabled={loadingPrivateClients} className="w-full mt-3 mb-2 px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm bg-white" />
              <select value={clientId} onChange={e => { setClientId(e.target.value); setIncludedClientIds([]); setIncludedClientSearch(''); setPreviewData(null); setStatementData(null); }} disabled={loadingPrivateClients} className="w-full px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm bg-white">
                <option value="">{loadingPrivateClients ? 'Loading payers...' : '-- Select payer --'}</option>
                {filteredPrivateClients.length === 0 && <option value="" disabled>{privateClientsError ? 'Payer loading failed' : privateClients.length === 0 ? 'No eligible payers found' : 'No payers match this search'}</option>}
                {filteredPrivateClients.map(c => <option key={c.id} value={c.id}>{c.first_name} {c.last_name}{c.client_number ? ' (' + c.client_number + ')' : ''}</option>)}
              </select>
              {privateClientsError && <p role="alert" className="text-xs text-rose-600 mt-1">Could not load payers: {privateClientsError}</p>}
            </div>
            {clientId && <div className="rounded-lg border border-emerald-200 bg-white p-3">
              <p className="text-xs font-semibold uppercase tracking-wide text-emerald-700">Selected payer</p>
              <p className="text-sm font-semibold text-slate-900 mt-1">{privateClients.find(c => c.id === clientId)?.first_name} {privateClients.find(c => c.id === clientId)?.last_name}</p>
              <p className="text-xs text-slate-500 mt-1">This person will be billed. Their own sessions are included automatically when applicable.</p>
            </div>}
            {clientId && <div className="rounded-lg border border-slate-200 bg-white p-3 space-y-3">
              <div>
                <p className="text-sm font-semibold text-slate-900">Step 2 — Add clients to the invoice or statement</p>
                <p className="text-xs text-slate-500 mt-1">Select the client profiles whose private sessions should be included under this payer.</p>
              </div>
              <div className="space-y-2">
                <label htmlFor="private-client-to-add" className="block text-xs font-semibold text-slate-700">Other clients to include</label>
                <div className="flex flex-col sm:flex-row gap-2">
                  <select
                    id="private-client-to-add"
                    value={includedClientSearch}
                    onChange={e => setIncludedClientSearch(e.target.value)}
                    className="flex-1 min-w-0 px-3 py-2.5 border border-slate-200 rounded-lg text-sm bg-white"
                  >
                    <option value="">-- Select another client --</option>
                    {privateClients
                      .filter(c => c.id !== clientId && (c.billing_client_id === clientId || c.primary_guardian_id === clientId) && !includedClientIds.includes(c.id))
                      .sort((a, b) => `${a.first_name || ''} ${a.last_name || ''}`.localeCompare(`${b.first_name || ''} ${b.last_name || ''}`))
                      .map(c => (
                        <option key={c.id} value={c.id}>
                          {`${c.first_name || ''} ${c.last_name || ''}`.trim()}{c.client_number ? ` (${c.client_number})` : ''}{c.is_minor ? ' · Child' : ''}
                        </option>
                      ))}
                  </select>
                  <button
                    type="button"
                    disabled={!includedClientSearch}
                    onClick={() => {
                      setIncludedClientIds(old => old.includes(includedClientSearch) ? old : [...old, includedClientSearch]);
                      setIncludedClientSearch('');
                      setPreviewData(null);
                      setStatementData(null);
                    }}
                    className="px-4 py-2.5 rounded-lg bg-emerald-700 text-white text-sm font-semibold disabled:opacity-40"
                  >
                    Add client
                  </button>
                </div>
                {privateClients.filter(c => includedClientIds.includes(c.id)).map(c => (
                  <div key={c.id} className="flex items-center justify-between gap-3 rounded-lg border border-emerald-100 bg-emerald-50 px-3 py-2">
                    <span className="text-sm text-slate-800">{c.first_name} {c.last_name}{c.is_minor ? ' · Child' : ''}</span>
                    <button type="button" onClick={() => { setIncludedClientIds(old => old.filter(id => id !== c.id)); setPreviewData(null); setStatementData(null); }} className="text-xs font-semibold text-rose-700 hover:text-rose-900">Remove</button>
                  </div>
                ))}
                {privateClients.filter(c => c.id !== clientId && (c.billing_client_id === clientId || c.primary_guardian_id === clientId)).length === 0 && <p className="text-xs text-slate-500">No linked client profiles found for this payer. You can continue with the payer's own sessions.</p>}
              </div>
              <p className="text-xs text-slate-600">{includedClientIds.length} additional client{includedClientIds.length === 1 ? '' : 's'} selected. The payer remains the person billed.</p>
              <button type="button" onClick={handleGenerateStatement} disabled={statementLoading || !startDate || !endDate} className="inline-flex items-center gap-2 px-3 py-2 border border-slate-300 rounded-lg text-sm font-medium text-slate-700 disabled:opacity-50">
                <FileText className="w-4 h-4" /> {statementLoading ? 'Preparing statement...' : 'Preview statement'}
              </button>
            </div>}
          </div>
          <div>
            <label className="block text-xs font-semibold text-slate-700 uppercase tracking-wider mb-1.5">
              Billing Period Start *
            </label>
            <input
              type="date"
              value={startDate}
              onChange={(e) => {
                setStartDate(e.target.value);
                setPreviewData(null);
              }}
              className="w-full px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
            />
          </div>

          <div>
            <label className="block text-xs font-semibold text-slate-700 uppercase tracking-wider mb-1.5">
              Billing Period End *
            </label>
            <input
              type="date"
              value={endDate}
              onChange={(e) => {
                setEndDate(e.target.value);
                setPreviewData(null);
              }}
              className="w-full px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
            />
          </div>

          <div className="sm:col-span-2">
            <label className="block text-xs font-semibold text-slate-700 uppercase tracking-wider mb-1.5">
              Payment Due Date (Optional)
            </label>
            <input
              type="date"
              value={dueDate}
              onChange={(e) => setDueDate(e.target.value)}
              className="w-full sm:w-1/2 px-3.5 py-2.5 border border-slate-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500"
            />
          </div>

          {payerType === 'organisation' && selectedOrgObj && (
            <div className="sm:col-span-2 pt-4 border-t border-slate-100 space-y-4">
              <div>
                <h3 className="text-sm font-bold text-slate-900">Invoice Details for {selectedOrgObj.name}</h3>
                <p className="text-xs text-slate-500 mt-0.5">
                  These values are prefilled from the corporate billing profile and can be overridden for this invoice.
                </p>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">Billing Contact</label>
                  <input value={billingContactName} onChange={(e) => setBillingContactName(e.target.value)} className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">Billing Email</label>
                  <input type="email" value={billingEmail} onChange={(e) => setBillingEmail(e.target.value)} className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">Billing Phone</label>
                  <input value={billingPhone} onChange={(e) => setBillingPhone(e.target.value)} className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
                <div>
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">PO / Reference</label>
                  <input value={purchaseOrderReference} onChange={(e) => setPurchaseOrderReference(e.target.value)} className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
                <div className="sm:col-span-2">
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">Billing Address</label>
                  <textarea rows="2" value={billingAddress} onChange={(e) => setBillingAddress(e.target.value)} className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
                <div className="sm:col-span-2">
                  <label className="block text-[11px] font-semibold text-slate-600 mb-1">Invoice Note</label>
                  <textarea rows="2" value={invoiceNotes} onChange={(e) => setInvoiceNotes(e.target.value)} placeholder="Optional note displayed on this invoice" className="w-full px-3 py-2 border border-slate-200 rounded-lg text-sm" />
                </div>
              </div>
              <div className="p-3 bg-slate-50 rounded-lg text-xs text-slate-600">
                Contract rates: Individual <b>{selectedOrgObj.billing_currency || 'BWP'} {selectedOrgObj.rate_individual ?? 'default'}</b> •
                Couple <b>{selectedOrgObj.billing_currency || 'BWP'} {selectedOrgObj.rate_couple ?? 'default'}</b> •
                Family <b>{selectedOrgObj.billing_currency || 'BWP'} {selectedOrgObj.rate_family ?? 'default'}</b>
              </div>
            </div>
          )}
        </div>

        <div className="pt-3 border-t border-slate-100 flex justify-end">
          <button
            type="button"
            onClick={handlePreview}
            disabled={previewLoading || (payerType === 'organisation' ? !organisationId : !clientId) || !startDate || !endDate || endDate < startDate}
            className="inline-flex items-center gap-2 px-4 py-2.5 bg-slate-900 hover:bg-slate-800 disabled:bg-slate-300 text-white text-sm font-medium rounded-lg shadow-sm transition-colors"
          >
            {previewLoading ? (
              <>
                <RefreshCw className="w-4 h-4 animate-spin" />
                Scanning Bookings...
              </>
            ) : (
              <>
                <Calculator className="w-4 h-4" />
                Preview Billable Sessions
              </>
            )}
          </button>
        </div>
      </div>

      {statementData && (
        <div className="statement-print-area bg-white border border-slate-200 rounded-xl shadow-sm overflow-hidden">
          <style>{`
            @media print {
              @page { size: A4; margin: 14mm; }
              body * { visibility: hidden !important; }
              .statement-print-area, .statement-print-area * { visibility: visible !important; }
              .statement-print-area { position: absolute; inset: 0; width: 100%; border: 0 !important; box-shadow: none !important; }
              .statement-no-print { display: none !important; }
              .statement-table { font-size: 10px !important; }
              .statement-table th, .statement-table td { padding: 7px 5px !important; }
            }
          `}</style>
          <div className="p-7 sm:p-9 space-y-7">
            <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-5 border-b-2 border-slate-900 pb-6">
              <div>
                <p className="text-xs font-bold uppercase tracking-[0.22em] text-emerald-700">Foundations Academy</p>
                <h2 className="mt-2 text-3xl font-bold tracking-tight text-slate-950">Statement of Account</h2>
                <p className="mt-2 text-sm text-slate-500">Private client account activity</p>
              </div>
              <div className="sm:text-right">
                <p className="text-xs uppercase tracking-wider text-slate-500">Statement period</p>
                <p className="mt-1 text-sm font-semibold text-slate-900">{statementData.period_start} — {statementData.period_end}</p>
                <p className="mt-3 text-xs text-slate-500">Generated {new Date().toLocaleDateString('en-GB')}</p>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-6">
              <div>
                <p className="text-[11px] font-bold uppercase tracking-wider text-slate-500">Account holder / Bill to</p>
                <p className="mt-2 text-lg font-semibold text-slate-950">{statementData.payer_name}</p>
                {statementData.payer_email && <p className="mt-1 text-sm text-slate-600">{statementData.payer_email}</p>}
                {statementData.payer_phone && <p className="text-sm text-slate-600">{statementData.payer_phone}</p>}
                {statementData.payer_address && <p className="text-sm text-slate-600">{statementData.payer_address}</p>}
              </div>
              <div className="sm:text-right">
                <p className="text-[11px] font-bold uppercase tracking-wider text-slate-500">Patients included</p>
                <p className="mt-2 text-sm leading-6 text-slate-800">{statementData.selected_clients.join(', ')}</p>
                <p className="mt-3 inline-flex rounded-full bg-emerald-50 px-3 py-1 text-xs font-semibold text-emerald-800">Private rates · Adult P500/hr · Child P400/hr</p>
              </div>
            </div>

            <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
              {[
                ['Invoices issued', statementData.totals.invoiced],
                ['Payments against invoices', statementData.totals.payments],
                ['Invoice balance', statementData.totals.outstanding],
                ['Uninvoiced session balance', statementData.totals.session_outstanding || 0]
              ].map(([label, amount]) => (
                <div key={label} className="rounded-lg border border-slate-200 p-3">
                  <p className="text-[10px] font-bold uppercase tracking-wide text-slate-500">{label}</p>
                  <p className="mt-2 text-lg font-bold tabular-nums text-slate-950">P{Number(amount || 0).toLocaleString('en-BW', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</p>
                </div>
              ))}
            </div>

            <div>
              <div className="flex items-end justify-between gap-3 mb-3">
                <div>
                  <h3 className="text-sm font-bold uppercase tracking-wider text-slate-900">Account activity</h3>
                  <p className="mt-1 text-xs text-slate-500">Charges, invoices and receipts recorded during the statement period.</p>
                </div>
                <p className="text-xs text-slate-500">{statementData.events.length} entries</p>
              </div>
              <div className="overflow-x-auto">
                <table className="statement-table w-full text-sm border-collapse">
                  <thead>
                    <tr className="bg-slate-100 text-left text-[10px] uppercase tracking-wider text-slate-600">
                      <th className="px-3 py-3">Date</th>
                      <th className="px-3 py-3">Reference</th>
                      <th className="px-3 py-3">Description</th>
                      <th className="px-3 py-3">Patient</th>
                      <th className="px-3 py-3 text-right">Debit</th>
                      <th className="px-3 py-3 text-right">Credit</th>
                    </tr>
                  </thead>
                  <tbody>
                    {statementData.events.map((event, index) => (
                      <tr key={`${event.type}-${event.booking_id || event.reference || index}-${index}`} className="border-b border-slate-200 align-top">
                        <td className="px-3 py-3 whitespace-nowrap text-slate-700">{event.date || '—'}</td>
                        <td className="px-3 py-3 text-xs text-slate-500">{event.reference || event.booking_id || '—'}</td>
                        <td className="px-3 py-3">
                          <p className="font-medium text-slate-900">{event.description}</p>
                          {event.notes && <p className="mt-1 text-xs text-slate-500">{event.notes}</p>}
                          {event.type === 'session' && event.billing_status === 'Billable' && <p className="mt-1 text-[10px] text-slate-500">{event.age_category} · {event.hours} hour(s) × P{Number(event.hourly_rate || 0).toFixed(2)}</p>}
                        </td>
                        <td className="px-3 py-3 text-slate-700">{event.client || '—'}</td>
                        <td className="px-3 py-3 text-right tabular-nums">{event.amount > 0 ? `P${Number(event.amount).toFixed(2)}` : '—'}</td>
                        <td className="px-3 py-3 text-right tabular-nums">{event.amount < 0 ? `P${Math.abs(Number(event.amount)).toFixed(2)}` : '—'}</td>
                      </tr>
                    ))}
                    {statementData.events.length === 0 && <tr><td colSpan="6" className="px-3 py-10 text-center text-sm text-slate-500">No account activity found for this period.</td></tr>}
                  </tbody>
                  <tfoot>
                    <tr className="border-t-2 border-slate-900 font-bold text-slate-950">
                      <td colSpan="4" className="px-3 py-3 text-right uppercase text-xs">Session charges / receipts</td>
                      <td className="px-3 py-3 text-right">P{Number(statementData.totals.session_charges || 0).toFixed(2)}</td>
                      <td className="px-3 py-3 text-right">P{Number(statementData.totals.session_payments || 0).toFixed(2)}</td>
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>

            <div className="flex flex-col sm:flex-row sm:justify-between gap-4 border-t border-slate-200 pt-5">
              <div className="text-xs text-slate-500 space-y-1">
                <p>Billable no-shows: <strong className="text-slate-800">{statementData.totals.billable_no_shows}</strong></p>
                <p>All amounts are in Botswana Pula (BWP).</p>
                <p>This statement is an account summary and should be read together with issued invoices and payment receipts.</p>
              </div>
              <div className="sm:text-right">
                <p className="text-xs uppercase tracking-wider text-slate-500">Invoice balance due</p>
                <p className="text-2xl font-bold tabular-nums text-slate-950">P{Number(statementData.totals.outstanding || 0).toLocaleString('en-BW', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</p>
              </div>
            </div>
          </div>
          <div className="statement-no-print border-t border-slate-200 bg-slate-50 p-4 flex justify-between items-center gap-3">
            <p className="text-xs text-slate-500">Admin-only payment reconciliation is kept outside the printable statement.</p>
            <button type="button" onClick={() => window.print()} className="px-4 py-2 bg-slate-900 text-white rounded-lg text-sm font-semibold">Print / Save PDF</button>
          </div>
          <div className="statement-no-print p-5 border-t border-slate-200 space-y-3">
            <h3 className="font-semibold text-slate-900">Session payment reconciliation</h3>
            {statementData.events.filter(event => event.type === 'session' && event.booking_id && event.billing_status === 'Billable').map(event => (
              <div key={event.booking_id} className="rounded-lg border border-slate-200 p-3">
                <div className="flex flex-col sm:flex-row sm:justify-between gap-1 mb-2">
                  <p className="text-sm font-medium text-slate-900">{event.date} · {event.client} · {event.description}</p>
                  <p className="text-xs text-slate-600">Agreed P{Number(event.negotiated_rate || 0).toFixed(2)} · Paid P{Number(event.amount_paid || 0).toFixed(2)} · Balance P{Number(event.balance || 0).toFixed(2)}</p>
                </div>
                <form onSubmit={e => handleRecordSessionPayment(e, event)} className="grid grid-cols-1 sm:grid-cols-5 gap-2">
                  <input name="negotiated_rate" type="number" min="0" step="0.01" required defaultValue={event.negotiated_rate ?? ''} aria-label="Agreed session rate" placeholder="Agreed rate" className="border rounded px-2 py-2 text-sm" />
                  <input name="amount_paid" type="number" min="0.01" step="0.01" aria-label="Amount received" placeholder="Amount received" className="border rounded px-2 py-2 text-sm" />
                  <input name="payment_date" type="date" aria-label="Payment date" className="border rounded px-2 py-2 text-sm" />
                  <input name="reference" type="text" aria-label="Payment reference" placeholder="Receipt reference" className="border rounded px-2 py-2 text-sm" />
                  <button type="submit" disabled={sessionPaymentSaving === event.booking_id} className="px-3 py-2 bg-emerald-700 text-white rounded text-sm">{sessionPaymentSaving === event.booking_id ? 'Saving…' : 'Record payment'}</button>
                  <label className="sm:col-span-5 flex items-center gap-2 text-xs text-slate-600"><input name="mark_paid" type="checkbox" /> Mark remaining balance paid in full</label>
                  <input name="notes" type="text" placeholder="Optional payment note" className="sm:col-span-5 border rounded px-2 py-2 text-sm" />
                </form>
              </div>
            ))}
          </div>
        </div>
      )}
      {previewError && (
        <div className="p-4 bg-rose-50 border border-rose-200 rounded-xl text-rose-800 text-sm flex items-start gap-2.5">
          <AlertCircle className="w-5 h-5 text-rose-600 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold">Unable to Preview Invoice</p>
            <p className="text-rose-700 mt-0.5">{previewError}</p>
          </div>
        </div>
      )}

      {/* Live Preview Section */}
      {displayedPreview && (
        <div className="bg-white p-6 rounded-xl border border-slate-200 shadow-sm space-y-5 animate-fadeIn">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-slate-100 pb-4">
            <div>
              <h2 className="text-base font-semibold text-slate-900 flex items-center gap-2">
                <CheckCircle2 className="w-5 h-5 text-emerald-600" />
                2. Billable Sessions Preview
              </h2>
              <p className="text-xs text-slate-500 mt-0.5">
                Eligible uninvoiced billable sessions (completed &amp; late-cancelled) for <span className="font-semibold text-slate-800">{displayedPreview.organisation_name}</span>.
              </p>
            </div>
            <div className="text-right">
              <span className="text-xs font-semibold text-slate-500 uppercase tracking-wider">Total Billable</span>
              <p className="text-xl font-bold text-slate-900">
                {displayedPreview.currency} {displayedPreview.total.toLocaleString('en-BW', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
              </p>
            </div>
          </div>

          {displayedPreview.total_sessions === 0 ? (
            <div className="p-8 text-center bg-slate-50 rounded-xl border border-dashed border-slate-300 text-slate-600">
              <AlertCircle className="w-8 h-8 mx-auto mb-2 text-amber-500" />
              <p className="font-semibold text-slate-800">No Uninvoiced Billable Sessions Found</p>
              <p className="text-xs text-slate-500 mt-1 max-w-md mx-auto">
                There are no completed or late-cancelled bookings for this organisation within the selected date range that have not already been billed.
              </p>
            </div>
          ) : (
            <>
              {/* Itemized Table */}
              <div className="overflow-x-auto border border-slate-100 rounded-lg">
                <table className="w-full text-left text-sm text-slate-600">
                  <thead className="bg-slate-50 text-xs font-semibold text-slate-500 uppercase tracking-wider border-b border-slate-200">
                    <tr>
                      <th className="px-4 py-3">Description</th>
                      <th className="px-4 py-3 text-center">Session Type</th>
                      <th className="px-4 py-3 text-center">Billable Hours</th>
                      <th className="px-4 py-3 text-right">Hourly Rate</th>
                      <th className="px-4 py-3 text-right">Line Total</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {displayedPreview.items.map((item, idx) => (
                      <tr key={idx} className="hover:bg-slate-50/50">
                        <td className="px-4 py-3 font-medium text-slate-900">
                          {item.description}
                        </td>
                        <td className="px-4 py-3 text-center capitalize text-slate-600">
                          {item.session_type}
                        </td>
                        <td className="px-4 py-3 text-center font-bold text-slate-800">
                          {item.quantity}
                        </td>
                        <td className="px-4 py-3 text-right font-mono text-slate-700">
                          {payerType === "private_client" ? <input type="number" min="0" step="0.01" aria-label={`${item.session_type} negotiated rate`} value={privateRateOverrides[item.session_type] ?? item.unit_price} onChange={e => setPrivateRateOverrides(current => ({ ...current, [item.session_type]: e.target.value }))} className="w-28 text-right px-2 py-1 border border-slate-200 rounded-md" /> : `BWP ${item.unit_price.toFixed(2)}`}
                        </td>
                        <td className="px-4 py-3 text-right font-bold font-mono text-slate-900">
                          BWP {item.line_total.toLocaleString('en-BW', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                  <tfoot className="bg-slate-50 font-bold border-t border-slate-200 text-slate-900">
                    <tr>
                      <td colSpan="2" className="px-4 py-3 text-right uppercase text-xs tracking-wider">
                        Total Billable Hours & Estimated Amount
                      </td>
                      <td className="px-4 py-3 text-center font-black text-emerald-700">
                        {displayedPreview.total_sessions}
                      </td>
                      <td></td>
                      <td className="px-4 py-3 text-right text-base text-emerald-700">
                        BWP {displayedPreview.total.toLocaleString('en-BW', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      </td>
                    </tr>
                  </tfoot>
                </table>
              </div>

              {/* Double-billing & Privacy notice */}
              <div className="p-3.5 bg-emerald-50 border border-emerald-200 rounded-lg text-xs text-emerald-800 flex items-start gap-2">
                <CheckCircle2 className="w-4 h-4 text-emerald-600 shrink-0 mt-0.5" />
                <p>
                  <b>Double-Billing Guard Active:</b> Generating this invoice will atomically link these {previewData.total_sessions} session(s) to the draft invoice, preventing duplicate billing in future runs.
                </p>
              </div>

              {createError && (
                <div className="p-3.5 bg-rose-50 border border-rose-200 rounded-lg text-xs text-rose-800 flex items-center gap-2">
                  <AlertCircle className="w-4 h-4 text-rose-600 shrink-0" />
                  <span>{createError}</span>
                </div>
              )}

              {/* Action Button */}
              <div className="pt-3 border-t border-slate-100 flex items-center justify-between">
                <p className="text-xs text-slate-500">
                  Initial status will be set to <span className="font-semibold text-amber-700">draft</span> for inspection before issuing.
                </p>
                <button
                  type="button"
                  onClick={handleGenerateInvoice}
                  disabled={creating}
                  className="inline-flex items-center gap-2 px-5 py-2.5 bg-emerald-600 hover:bg-emerald-700 disabled:bg-emerald-400 text-white font-medium rounded-lg shadow transition-colors"
                >
                  {creating ? (
                    <>
                      <RefreshCw className="w-4 h-4 animate-spin" />
                      Creating Invoice...
                    </>
                  ) : (
                    <>
                      <FileText className="w-4 h-4" />
                      Generate Draft Invoice
                    </>
                  )}
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
};

export default AdminInvoiceCreate;
