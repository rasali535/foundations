import { catInputToIso, catDateTimeInput } from '../../utils/clinicalTime';
import React, { useState, useEffect } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { api, useAdminAuth } from '../AdminAuthContext';
import {
  User,
  ArrowLeft,
  Mail,
  Phone,
  MapPin,
  Calendar,
  Building,
  FileText,
  Clock,
  Pin,
  Plus,
  Trash2,
  Edit2,
  CalendarPlus,
  Activity,
  AlertCircle,
  Video,
  Building2,
  X,
  Check,
  ShieldCheck,
  RotateCcw
} from 'lucide-react';
import { SESSION_TYPE_COLORS, SESSION_MODE_CONFIG, STATUS_CONFIG, formatSessionDateTime } from '../AdminConstants';

const AdminClientDetail = () => {
  const { id } = useParams();
  const navigate = useNavigate();
  const { user } = useAdminAuth();

  const [profile, setProfile] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [activeTab, setActiveTab] = useState('bookings'); // bookings, intakes, notes, activity
  const [corporateEntitlement, setCorporateEntitlement] = useState(null);
  const [extraSessions, setExtraSessions] = useState('1');
  const [extraSessionReason, setExtraSessionReason] = useState('');
  const [approvalBusy, setApprovalBusy] = useState(false);
  const [approvalMessage, setApprovalMessage] = useState('');

  // Note creation state
  const [newNoteContent, setNewNoteContent] = useState('');
  const [newNotePinned, setNewNotePinned] = useState(false);
  const [noteSubmitting, setNoteSubmitting] = useState(false);

  // Quick Book modal state
  const [bookModalOpen, setBookModalOpen] = useState(false);
  const [therapists, setTherapists] = useState([]);
  const [bookForm, setBookForm] = useState({
    therapist_id: '',
    session_type: 'individual',
    session_mode: 'in_person',
    starts_at: '',
    notes: ''
  });
  const [bookLoading, setBookLoading] = useState(false);
  const [bookError, setBookError] = useState('');

  // Intake detail modal state (Read-Only)
  const [selectedIntake, setSelectedIntake] = useState(null);
  const [intakeModalOpen, setIntakeModalOpen] = useState(false);
  const [intakeLoading, setIntakeLoading] = useState(false);

  // Historical organisation migration state
  const [orgLinkModalOpen, setOrgLinkModalOpen] = useState(false);
  const [organisations, setOrganisations] = useState([]);
  const [selectedOrganisationId, setSelectedOrganisationId] = useState('');
  const [selectedHistoricalBookingIds, setSelectedHistoricalBookingIds] = useState([]);
  const [historicalSessionRows, setHistoricalSessionRows] = useState([
    { starts_at: '', session_type: 'individual', session_mode: 'in_person', notes: '' }
  ]);
  const [addToRoster, setAddToRoster] = useState(true);
  const [orgLinkBusy, setOrgLinkBusy] = useState(false);
  const [orgLinkError, setOrgLinkError] = useState('');

  const handleOpenIntake = async (intakeId) => {
    setIntakeLoading(true);
    setIntakeModalOpen(true);
    try {
      const res = await api.get(`/crm/clients/${id}/intakes/${intakeId}`);
      setSelectedIntake(res.data);
    } catch (err) {
      console.warn('Could not fetch single intake details:', err);
      const local = (profile?.intakes || []).find(i => i.id === intakeId);
      setSelectedIntake(local || null);
    } finally {
      setIntakeLoading(false);
    }
  };

  const fetchProfile = React.useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.get(`/crm/clients/${id}`);
      setProfile(res.data);
      if (res.data?.client?.organisation_id) {
        try {
          const entitlementRes = await api.get(`/admin-ops/corporate-entitlements/client/${id}`);
          setCorporateEntitlement(entitlementRes.data);
        } catch (entitlementErr) {
          console.warn('Could not load corporate entitlement:', entitlementErr);
          setCorporateEntitlement(null);
        }
      } else {
        setCorporateEntitlement(null);
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Failed to load client profile.');
    } finally {
      setLoading(false);
    }
  }, [id]);

  const fetchTherapists = React.useCallback(async () => {
    try {
      const res = await api.get('/therapists?active_only=true');
      setTherapists(res.data || []);
      if (res.data?.length > 0) {
        setBookForm(prev => ({ ...prev, therapist_id: res.data[0].id }));
      }
    } catch (err) {
      console.warn('Could not load therapists for booking modal:', err);
    }
  }, []);

  useEffect(() => {
    fetchProfile();
    fetchTherapists();
  }, [fetchProfile, fetchTherapists]);

  const handleOpenOrganisationLink = async () => {
    setOrgLinkError('');
    setSelectedHistoricalBookingIds([]);
    setHistoricalSessionRows([
      { starts_at: '', session_type: 'individual', session_mode: 'in_person', notes: '' }
    ]);
    setAddToRoster(true);
    try {
      const res = await api.get('/admin-ops/organisations');
      const rows = res.data || [];
      setOrganisations(rows);
      const preferred = profile?.client?.organisation_id || rows[0]?.id || '';
      setSelectedOrganisationId(preferred);
      setOrgLinkModalOpen(true);
    } catch (err) {
      setOrgLinkError(err.response?.data?.detail || 'Could not load organisations.');
      setOrgLinkModalOpen(true);
    }
  };

  const toggleHistoricalBooking = (bookingId) => {
    setSelectedHistoricalBookingIds(prev =>
      prev.includes(bookingId)
        ? prev.filter(idValue => idValue !== bookingId)
        : [...prev, bookingId]
    );
  };

  const addHistoricalSessionRow = () => {
    setHistoricalSessionRows(prev => [
      ...prev,
      { starts_at: '', session_type: 'individual', session_mode: 'in_person', notes: '' }
    ]);
  };

  const updateHistoricalSessionRow = (index, field, value) => {
    setHistoricalSessionRows(prev =>
      prev.map((row, rowIndex) => rowIndex === index ? { ...row, [field]: value } : row)
    );
  };

  const removeHistoricalSessionRow = (index) => {
    setHistoricalSessionRows(prev => {
      const next = prev.filter((_, rowIndex) => rowIndex !== index);
      return next.length > 0
        ? next
        : [{ starts_at: '', session_type: 'individual', session_mode: 'in_person', notes: '' }];
    });
  };

  const handleHistoricalOrganisationLink = async (e) => {
    e.preventDefault();
    if (!selectedOrganisationId) {
      setOrgLinkError('Choose an organisation.');
      return;
    }
    const manualSessions = historicalSessionRows
      .filter(row => row.starts_at)
      .map(row => ({
        starts_at: catInputToIso(row.starts_at),
        session_type: row.session_type,
        session_mode: row.session_mode,
        notes: row.notes?.trim() || null
      }));

    if (selectedHistoricalBookingIds.length === 0 && manualSessions.length === 0) {
      setOrgLinkError('Select an existing booking or add at least one historical session.');
      return;
    }

    setOrgLinkBusy(true);
    setOrgLinkError('');
    try {
      await api.post(`/crm/clients/${id}/organisation-link`, {
        organisation_id: selectedOrganisationId,
        booking_ids: selectedHistoricalBookingIds,
        historical_sessions: manualSessions,
        add_to_roster: addToRoster
      });
      setOrgLinkModalOpen(false);
      setSelectedHistoricalBookingIds([]);
      setHistoricalSessionRows([
        { starts_at: '', session_type: 'individual', session_mode: 'in_person', notes: '' }
      ]);
      await fetchProfile();
    } catch (err) {
      setOrgLinkError(err.response?.data?.detail || 'Could not link historical organisation sessions.');
    } finally {
      setOrgLinkBusy(false);
    }
  };

  const handleAddNote = async (e) => {
    e.preventDefault();
    if (!newNoteContent.trim()) return;
    setNoteSubmitting(true);
    try {
      await api.post(`/crm/clients/${id}/notes`, {
        content: newNoteContent.trim(),
        is_pinned: newNotePinned
      });
      setNewNoteContent('');
      setNewNotePinned(false);
      fetchProfile();
    } catch (err) {
      alert('Failed to save note.');
    } finally {
      setNoteSubmitting(false);
    }
  };

  const handleDeleteNote = async (noteId) => {
    if (!window.confirm('Delete this administrative note?')) return;
    try {
      await api.delete(`/crm/notes/${noteId}`);
      fetchProfile();
    } catch (err) {
      alert('Failed to delete note.');
    }
  };

  const handleTogglePin = async (note) => {
    try {
      await api.put(`/crm/notes/${note.id}`, {
        is_pinned: !note.is_pinned
      });
      fetchProfile();
    } catch (err) {
      alert('Failed to toggle note pin.');
    }
  };

  const handleCreateBooking = async (e) => {
    e.preventDefault();
    setBookError('');
    setBookLoading(true);
    try {
      await api.post('/bookings', {
        client_id: id,
        therapist_id: bookForm.therapist_id,
        session_type: bookForm.session_type,
        session_mode: bookForm.session_mode,
        starts_at: catInputToIso(bookForm.starts_at),
        notes: bookForm.notes,
        send_notifications: true,
        source: 'admin'
      });
      setBookModalOpen(false);
      setBookForm({
        therapist_id: therapists[0]?.id || '',
        session_type: 'individual',
        session_mode: 'in_person',
        starts_at: '',
        notes: ''
      });
      fetchProfile();
    } catch (err) {
      setBookError(err.response?.data?.detail || 'Failed to schedule booking.');
    } finally {
      setBookLoading(false);
    }
  };

  const handleApproveExtraSessions = async () => {
    const amount = parseInt(extraSessions, 10);
    if (!amount || amount < 1) {
      setApprovalMessage('Enter at least 1 additional session.');
      return;
    }
    setApprovalBusy(true);
    setApprovalMessage('');
    try {
      await api.post(`/admin-ops/corporate-entitlements/client/${id}/approve-extra`, {
        extra_sessions: amount,
        reason: extraSessionReason.trim() || null
      });
      setApprovalMessage(`${amount} additional session(s) approved.`);
      setExtraSessions('1');
      setExtraSessionReason('');
      await fetchProfile();
    } catch (err) {
      setApprovalMessage(err.response?.data?.detail || 'Could not approve additional sessions.');
    } finally {
      setApprovalBusy(false);
    }
  };

  if (loading) {
    return (
      <div className="py-12 flex flex-col items-center justify-center gap-3">
        <div className="w-8 h-8 border-4 border-emerald-600 border-t-transparent rounded-full animate-spin"></div>
        <p className="text-sm text-slate-500">Loading client profile...</p>
      </div>
    );
  }

  if (error || !profile) {
    return (
      <div className="space-y-4 max-w-4xl mx-auto">
        <Link to="/admin/crm/clients" className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-600 hover:text-slate-900">
          <ArrowLeft className="w-4 h-4" />
          <span>Back to Clients Directory</span>
        </Link>
        <div className="p-6 bg-rose-50 border border-rose-200 rounded-xl text-rose-700 text-sm">
          {error || 'Client profile not found.'}
        </div>
      </div>
    );
  }

  const { client, intakes, bookings, notes, activity_logs, primary_guardian, dependents = [] } = profile;

  return (
    <div className="space-y-6 max-w-7xl mx-auto">
      {/* Top Breadcrumb & Actions */}
      <div className="flex items-center justify-between">
        <Link
          to="/admin/crm/clients"
          className="inline-flex items-center gap-1.5 text-xs font-semibold text-slate-600 hover:text-slate-900 bg-white px-3 py-1.5 rounded-lg border border-slate-200"
        >
          <ArrowLeft className="w-4 h-4" />
          <span>Back to Directory</span>
        </Link>
        <div className="flex items-center gap-2">
          {['super_admin', 'admin'].includes(user?.role) && (
            <button
              onClick={handleOpenOrganisationLink}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 bg-indigo-50 hover:bg-indigo-100 text-indigo-700 text-xs font-semibold rounded-xl border border-indigo-100 transition"
            >
              <Building2 className="w-4 h-4" />
              <span>{client.organisation_id ? 'Add Historical Org Sessions' : 'Assign Organisation'}</span>
            </button>
          )}
          <button
            onClick={() => setBookModalOpen(true)}
            className="inline-flex items-center gap-1.5 px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold rounded-xl shadow transition"
          >
            <CalendarPlus className="w-4 h-4" />
            <span>Book Appointment</span>
          </button>
        </div>
      </div>

      {/* Client Overview Card */}
      <div className="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-6">
        <div className="flex flex-col md:flex-row md:items-start justify-between gap-6">
          <div className="flex items-start gap-4">
            <div className="w-16 h-16 rounded-2xl bg-gradient-to-tr from-emerald-600 to-teal-500 text-white flex items-center justify-center font-black text-2xl shadow-md shrink-0">
              {client.first_name?.charAt(0)}{client.last_name?.charAt(0)}
            </div>
            <div>
              <div className="flex items-center gap-2.5">
                <h1 className="text-xl sm:text-2xl font-black text-slate-900">
                  {client.first_name} {client.last_name}
                </h1>
                <span className="font-mono text-xs px-2.5 py-0.5 rounded-md bg-slate-100 text-slate-700 font-bold border border-slate-200">
                  {client.client_number}
                </span>
                <span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${
                  client.status === 'active' ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100 text-slate-600'
                }`}>
                  {client.status}
                </span>
                {client.is_minor && (
                  <span className="px-2 py-0.5 rounded-full text-xs font-semibold bg-amber-100 text-amber-800">
                    Minor / Dependant
                  </span>
                )}
                {client.record_role === 'guardian_only' && (
                  <span className="px-2 py-0.5 rounded-full text-xs font-semibold bg-indigo-100 text-indigo-800">
                    Guardian Only (Non-Patient)
                  </span>
                )}
              </div>
              <p className="text-xs text-slate-500 mt-1">
                {client.organisation_name ? `Corporate Client (${client.organisation_name})` : 'Individual Private Client'}
                {primary_guardian && (
                  <>
                    {' • '}Responsible Guardian:{' '}
                    <Link to={`/admin/crm/clients/${primary_guardian.id}`} className="font-semibold text-emerald-700 hover:underline">
                      {primary_guardian.first_name} {primary_guardian.last_name} ({primary_guardian.client_number})
                    </Link>
                    {primary_guardian.phone ? ` · ${primary_guardian.phone}` : ''}
                  </>
                )}
              </p>
              {dependents.length > 0 && (
                <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                  <span className="font-semibold text-slate-600">Linked Dependants:</span>
                  {dependents.map((dep) => (
                    <Link
                      key={dep.id}
                      to={`/admin/crm/clients/${dep.id}`}
                      className="px-2.5 py-0.5 rounded-full bg-amber-50 border border-amber-200 text-amber-800 font-semibold hover:bg-amber-100 transition"
                    >
                      {dep.first_name} {dep.last_name} ({dep.guardian_relationship || 'child'})
                    </Link>
                  ))}
                </div>
              )}

              {/* Contact metadata row */}
              <div className="flex flex-wrap items-center gap-4 mt-3 text-xs text-slate-600">
                <div className="flex items-center gap-1.5">
                  <Mail className="w-3.5 h-3.5 text-slate-400" />
                  <span>{client.email || 'No email provided'}</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <Phone className="w-3.5 h-3.5 text-slate-400" />
                  <span>{client.phone || 'No phone provided'}</span>
                </div>
                {client.location && (
                  <div className="flex items-center gap-1.5">
                    <MapPin className="w-3.5 h-3.5 text-slate-400" />
                    <span>{client.location}</span>
                  </div>
                )}
                {client.date_of_birth && (
                  <div className="flex items-center gap-1.5">
                    <Calendar className="w-3.5 h-3.5 text-slate-400" />
                    <span>DOB: {client.date_of_birth}</span>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Quick Metrics */}
          <div className="flex items-center gap-4 p-4 bg-slate-50 border border-slate-100 rounded-xl shrink-0">
            <div className="text-center px-2">
              <span className="text-[11px] text-slate-400 font-medium">Sessions</span>
              <p className="text-lg font-black text-slate-800">{bookings.length}</p>
            </div>
            <div className="w-px h-8 bg-slate-200" />
            <div className="text-center px-2">
              <span className="text-[11px] text-slate-400 font-medium">Intakes</span>
              <p className="text-lg font-black text-slate-800">{intakes.length}</p>
            </div>
            <div className="w-px h-8 bg-slate-200" />
            <div className="text-center px-2">
              <span className="text-[11px] text-slate-400 font-medium">Admin Notes</span>
              <p className="text-lg font-black text-slate-800">{notes.length}</p>
            </div>
          </div>
        </div>
      </div>

      {client.organisation_id && (
        <div className="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
          <div className="flex flex-col lg:flex-row lg:items-start justify-between gap-5">
            <div>
              <div className="flex items-center gap-2">
                <ShieldCheck className="w-4 h-4 text-emerald-700" />
                <h3 className="text-sm font-bold text-slate-900">Corporate Session Entitlement</h3>
              </div>
              {corporateEntitlement?.roster_member ? (
                <div className="mt-3 grid grid-cols-3 gap-3 max-w-xl">
                  <div className="p-3 rounded-xl bg-slate-50">
                    <span className="text-[10px] uppercase font-bold text-slate-400">Allocated</span>
                    <p className="text-lg font-black text-slate-900">{corporateEntitlement.entitlement?.limit ?? 0}</p>
                  </div>
                  <div className="p-3 rounded-xl bg-slate-50">
                    <span className="text-[10px] uppercase font-bold text-slate-400">Used</span>
                    <p className="text-lg font-black text-slate-900">{corporateEntitlement.entitlement?.used ?? 0}</p>
                  </div>
                  <div className="p-3 rounded-xl bg-emerald-50">
                    <span className="text-[10px] uppercase font-bold text-emerald-700">Remaining</span>
                    <p className="text-lg font-black text-emerald-800">{corporateEntitlement.entitlement?.remaining ?? 0}</p>
                  </div>
                  <p className="col-span-3 text-[11px] text-slate-500">
                    Base allocation: 4 sessions. Therapist-approved extras: {corporateEntitlement.entitlement?.extra ?? 0}.
                  </p>
                </div>
              ) : (
                <div className="mt-3 p-3 bg-amber-50 border border-amber-200 rounded-xl text-xs text-amber-800">
                  This corporate client is not linked to an active employee roster email. Self-service booking is blocked until the roster is corrected.
                </div>
              )}
            </div>

            {corporateEntitlement?.roster_member && ['therapist', 'clinical_admin'].includes(user?.role) && (
              <div className="w-full lg:max-w-sm p-4 rounded-xl border border-emerald-200 bg-emerald-50/50">
                <h4 className="text-xs font-bold text-emerald-900">Approve Additional Sessions</h4>
                <p className="text-[10px] text-emerald-800 mt-1">
                  Use only after clinical review. The approval is recorded in the audit trail.
                </p>
                <div className="mt-3 flex gap-2">
                  <input
                    type="number"
                    min="1"
                    max="20"
                    value={extraSessions}
                    onChange={(e) => setExtraSessions(e.target.value)}
                    className="w-20 px-2 py-2 border border-emerald-200 rounded-lg text-xs"
                  />
                  <input
                    value={extraSessionReason}
                    onChange={(e) => setExtraSessionReason(e.target.value)}
                    placeholder="Reason / approval note"
                    className="flex-1 px-3 py-2 border border-emerald-200 rounded-lg text-xs"
                  />
                  <button
                    type="button"
                    onClick={handleApproveExtraSessions}
                    disabled={approvalBusy}
                    className="px-3 py-2 bg-emerald-700 hover:bg-emerald-800 disabled:opacity-50 text-white text-xs font-bold rounded-lg"
                  >
                    {approvalBusy ? '...' : 'Approve'}
                  </button>
                </div>
                {approvalMessage && <p className="mt-2 text-[11px] text-slate-600">{approvalMessage}</p>}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Profile Navigation Tabs */}
      <div className="flex items-center gap-2 border-b border-slate-200 pb-px">
        {[
          { key: 'bookings', label: `Bookings (${bookings.length})`, icon: Calendar },
          { key: 'intakes', label: `Intake History (${intakes.length})`, icon: FileText },
          { key: 'notes', label: `CRM Admin Notes (${notes.length})`, icon: Pin },
          { key: 'activity', label: `Activity Trail (${activity_logs.length})`, icon: Activity }
        ].map((tab) => {
          const Icon = tab.icon;
          const isActive = activeTab === tab.key;
          return (
            <button
              key={tab.key}
              onClick={() => setActiveTab(tab.key)}
              className={`flex items-center gap-2 px-4 py-2.5 text-xs font-bold rounded-t-xl transition-all border-b-2 ${
                isActive
                  ? 'border-emerald-600 text-emerald-700 bg-white shadow-sm'
                  : 'border-transparent text-slate-500 hover:text-slate-700 hover:bg-slate-100'
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              <span>{tab.label}</span>
            </button>
          );
        })}
      </div>

      {/* Tab 1: Bookings */}
      {activeTab === 'bookings' && (
        <div className="bg-white rounded-2xl border border-slate-200/80 shadow-sm overflow-hidden">
          <div className="p-5 border-b border-slate-100 flex items-center justify-between">
            <h3 className="font-bold text-slate-900 text-sm">Client Appointment History</h3>
            <button
              onClick={() => setBookModalOpen(true)}
              className="px-3 py-1.5 bg-emerald-50 hover:bg-emerald-100 text-emerald-700 text-xs font-bold rounded-lg transition"
            >
              + Add Session
            </button>
          </div>
          <div className="divide-y divide-slate-100">
            {bookings.length === 0 ? (
              <div className="p-8 text-center text-slate-400 text-xs">
                No appointments booked for this client yet.
              </div>
            ) : (
              bookings.map((b) => {
                const typeConf = SESSION_TYPE_COLORS[b.session_type] || SESSION_TYPE_COLORS.individual;
                const modeConf = SESSION_MODE_CONFIG[b.session_mode] || SESSION_MODE_CONFIG.in_person;
                const statusConf = STATUS_CONFIG[b.status] || STATUS_CONFIG.confirmed;
                const dt = formatSessionDateTime(b.starts_at);

                return (
                  <div key={b.id} className="p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 hover:bg-slate-50/60">
                    <div className="flex items-start gap-3">
                      <div className="flex flex-col items-center justify-center w-12 h-12 bg-slate-100 rounded-xl text-slate-700 shrink-0">
                        <span className="text-xs font-bold">{dt.time}</span>
                        <span className="text-[9px] text-slate-400">CAT</span>
                      </div>
                      <div>
                        <div className="flex items-center gap-2">
                          <span className="text-xs font-bold text-slate-900">{dt.date}</span>
                          <span className={`text-[10px] font-semibold px-2 py-0.2 rounded-full ${typeConf.badge}`}>
                            {typeConf.label}
                          </span>
                          <span className={`text-[10px] font-semibold px-2 py-0.2 rounded-full ${modeConf.badge} flex items-center gap-1`}>
                            {b.session_mode === 'virtual' ? <Video className="w-2.5 h-2.5" /> : <Building2 className="w-2.5 h-2.5" />}
                            <span>{modeConf.label}</span>
                          </span>
                          <span className={`text-[10px] font-semibold px-2 py-0.2 rounded-full ${statusConf.badge}`}>
                            {statusConf.label}
                          </span>
                          {b.organisation_name && (
                            <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-indigo-50 text-indigo-700 border border-indigo-100">
                              {b.organisation_name}
                            </span>
                          )}
                        </div>
                        <p className="text-xs text-slate-500 mt-1">
                          Therapist: <strong className="text-slate-700">{b.therapist_name}</strong>
                          {b.location && ` • Location: ${b.location}`}
                        </p>
                        {b.virtual_meeting_link && (
                          <a href={b.virtual_meeting_link} target="_blank" rel="noreferrer" className="text-[11px] text-cyan-600 hover:underline mt-0.5 block">
                            Meeting Link: {b.virtual_meeting_link}
                          </a>
                        )}
                        {b.notes && <p className="text-[11px] text-slate-400 mt-0.5 italic">Note: {b.notes}</p>}
                      </div>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Tab 2: Intake Forms */}
      {activeTab === 'intakes' && (
        <div className="space-y-4">
          {intakes.length === 0 ? (
            <div className="bg-white p-8 rounded-2xl border border-slate-200 text-center text-slate-400 text-xs">
              No intake forms recorded for this client.
            </div>
          ) : (
            [...intakes]
              .sort((a, b) => new Date(b.submitted_at || b.created_at) - new Date(a.submitted_at || a.created_at))
              .map((intake, idx) => {
                const sub = intake.submission_data || {};
                const dt = formatSessionDateTime(intake.submitted_at || intake.created_at);
                return (
                  <div key={intake.id} className="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5 space-y-4">
                    <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pb-3 border-b border-slate-100">
                      <div className="flex items-center gap-2.5">
                        <FileText className="w-5 h-5 text-emerald-600" />
                        <div>
                          <h4 className="font-bold text-slate-900 text-sm">
                            Intake Submission #{intakes.length - idx}
                          </h4>
                          <span className="text-[11px] text-slate-400">Received on {dt.full}</span>
                        </div>
                      </div>
                      <div className="flex items-center gap-2">
                        {intake.is_high_risk ? (
                          <span className="px-2.5 py-1 rounded-full text-xs font-bold bg-rose-100 text-rose-800 border border-rose-300">
                            High Priority Escalation
                          </span>
                        ) : (
                          <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-100 text-emerald-800 border border-emerald-300">
                            Routine Counselling Triage
                          </span>
                        )}
                        <button
                          onClick={() => handleOpenIntake(intake.id)}
                          className="px-3 py-1.5 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold rounded-lg shadow transition inline-flex items-center gap-1.5"
                        >
                          <FileText className="w-3.5 h-3.5" />
                          <span>View Full Intake</span>
                        </button>
                      </div>
                    </div>

                    <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
                      <div className="p-3 bg-slate-50 rounded-xl space-y-1.5">
                        <p className="font-bold text-slate-700 uppercase tracking-wider text-[10px]">Reason for Seeking Therapy</p>
                        <p className="text-slate-800 font-medium">{sub.reason_for_seeking_therapy || sub.reason || 'None specified'}</p>
                      </div>
                      <div className="p-3 bg-slate-50 rounded-xl space-y-1.5">
                        <p className="font-bold text-slate-700 uppercase tracking-wider text-[10px]">Emergency Contact</p>
                        <p className="text-slate-800">
                          {sub.emergency_contact_name || sub.emergency_name || 'N/A'} ({sub.emergency_contact_relationship || sub.emergency_relationship || 'Relation'}) • {sub.emergency_contact_phone || sub.emergency_phone || 'N/A'}
                        </p>
                      </div>
                    </div>

                    <div className="p-3 bg-slate-50 rounded-xl space-y-1 text-xs">
                      <p className="font-bold text-slate-700 uppercase tracking-wider text-[10px]">Safety & Wellbeing Screen</p>
                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-1 text-[11px]">
                        <div>Self Harm: <strong className={sub.self_harm === 'Yes' || sub.safety_screen?.self_harm === 'Yes' ? 'text-rose-600 font-bold' : ''}>{sub.safety_screen?.self_harm || sub.self_harm || 'No'}</strong></div>
                        <div>Harm Others: <strong className={sub.harm_others === 'Yes' || sub.safety_screen?.harm_others === 'Yes' ? 'text-rose-600 font-bold' : ''}>{sub.safety_screen?.harm_others || sub.harm_others || 'No'}</strong></div>
                        <div>Unsafe Env: <strong className={sub.unsafe === 'Yes' || sub.safety_screen?.unsafe_environment === 'Yes' ? 'text-rose-600 font-bold' : ''}>{sub.safety_screen?.unsafe_environment || sub.unsafe || 'No'}</strong></div>
                        <div>Abuse: <strong className={sub.abuse === 'Yes' || sub.safety_screen?.abuse_experienced === 'Yes' ? 'text-rose-600 font-bold' : ''}>{sub.safety_screen?.abuse_experienced || sub.abuse || 'No'}</strong></div>
                      </div>
                    </div>
                  </div>
                );
              })
          )}
        </div>
      )}

      {/* Tab 3: CRM Administrative Notes */}
      {activeTab === 'notes' && (
        <div className="space-y-6">
          {/* Note Input Card */}
          <div className="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
            <div className="mb-3">
              <h3 className="font-bold text-slate-900 text-sm">Add Administrative Note</h3>
              <p className="text-[11px] text-amber-700 font-medium bg-amber-50 px-2 py-1 rounded border border-amber-200 mt-1">
                Notice: Administrative CRM notes are for logistics, scheduling, and admin follow-ups only. Never enter confidential clinical assessments here.
              </p>
            </div>
            <form onSubmit={handleAddNote} className="space-y-3">
              <textarea
                required
                rows={3}
                value={newNoteContent}
                onChange={(e) => setNewNoteContent(e.target.value)}
                placeholder="e.g. Client requested Tuesday morning slots. Resent confirmation SMS."
                className="w-full p-3 border border-slate-200 rounded-xl text-xs focus:ring-2 focus:ring-emerald-500"
              />
              <div className="flex items-center justify-between">
                <label className="flex items-center gap-2 text-xs text-slate-600 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={newNotePinned}
                    onChange={(e) => setNewNotePinned(e.target.checked)}
                    className="rounded border-slate-300 text-emerald-600 focus:ring-emerald-500"
                  />
                  <span>Pin this note to top</span>
                </label>
                <button
                  type="submit"
                  disabled={noteSubmitting}
                  className="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold rounded-lg shadow disabled:opacity-50"
                >
                  {noteSubmitting ? 'Saving...' : 'Post Admin Note'}
                </button>
              </div>
            </form>
          </div>

          {/* Notes List */}
          <div className="space-y-3">
            {notes.length === 0 ? (
              <div className="bg-white p-8 rounded-2xl border border-slate-200 text-center text-slate-400 text-xs">
                No administrative notes added yet.
              </div>
            ) : (
              notes.map((note) => {
                const dt = formatSessionDateTime(note.created_at);
                return (
                  <div
                    key={note.id}
                    className={`bg-white rounded-xl border p-4 shadow-sm transition ${
                      note.is_pinned ? 'border-amber-300 bg-amber-50/20' : 'border-slate-200'
                    }`}
                  >
                    <div className="flex items-center justify-between pb-2 mb-2 border-b border-slate-100">
                      <div className="flex items-center gap-2">
                        {note.is_pinned && (
                          <span className="flex items-center gap-1 text-[10px] font-bold text-amber-700 bg-amber-100 px-1.5 py-0.5 rounded">
                            <Pin className="w-2.5 h-2.5" /> Pinned
                          </span>
                        )}
                        <span className="font-bold text-xs text-slate-800">{note.author_name}</span>
                        <span className="text-[10px] text-slate-400">• {dt.full}</span>
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          onClick={() => handleTogglePin(note)}
                          className={`p-1 rounded text-xs ${note.is_pinned ? 'text-amber-600 hover:bg-amber-100' : 'text-slate-400 hover:bg-slate-100'}`}
                          title="Toggle Pin"
                        >
                          <Pin className="w-3.5 h-3.5" />
                        </button>
                        <button
                          onClick={() => handleDeleteNote(note.id)}
                          className="p-1 rounded text-rose-400 hover:text-rose-600 hover:bg-rose-50"
                          title="Delete Note"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                    <p className="text-xs text-slate-800 whitespace-pre-wrap leading-relaxed">
                      {note.content}
                    </p>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Tab 4: Activity & Audit Trail */}
      {activeTab === 'activity' && (
        <div className="bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
          <h3 className="font-bold text-slate-900 text-sm mb-4">Immutable Audit Trail for this Client</h3>
          <div className="space-y-3">
            {activity_logs.length === 0 ? (
              <p className="text-xs text-slate-400">No activity events recorded.</p>
            ) : (
              activity_logs.map((log) => {
                const dt = formatSessionDateTime(log.created_at);
                return (
                  <div key={log.id} className="text-xs border-l-2 border-emerald-500 pl-3 py-1 bg-slate-50/50 rounded-r-lg">
                    <div className="flex items-center justify-between">
                      <span className="font-bold text-slate-800 capitalize">
                        {log.action.replace(/_/g, ' ')}
                      </span>
                      <span className="text-[10px] text-slate-400">{dt.full}</span>
                    </div>
                    <p className="text-[11px] text-slate-500 mt-0.5">
                      Actor: {log.actor_name || log.actor_user_id || 'System / Client'}
                    </p>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Historical Organisation Attribution Modal */}
      {orgLinkModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/70 backdrop-blur-sm">
          <div className="bg-white w-full max-w-2xl max-h-[90vh] rounded-2xl shadow-2xl border border-slate-200 flex flex-col overflow-hidden">
            <div className="p-5 border-b border-slate-100 flex items-center justify-between">
              <div>
                <h3 className="font-bold text-slate-900 text-base">Link Historical Organisation Sessions</h3>
                <p className="text-xs text-slate-500 mt-1">
                  Assign {client.first_name} to an organisation and select the exact previous booking dates that were organisation-sponsored.
                </p>
              </div>
              <button onClick={() => setOrgLinkModalOpen(false)} className="p-1 text-slate-400 hover:text-slate-600 rounded">
                <X className="w-5 h-5" />
              </button>
            </div>

            <form onSubmit={handleHistoricalOrganisationLink} className="flex-1 min-h-0 flex flex-col">
              <div className="p-5 space-y-4 overflow-y-auto">
                {orgLinkError && (
                  <div className="p-3 bg-rose-50 border border-rose-200 rounded-xl text-rose-700 text-xs flex items-start gap-2">
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{typeof orgLinkError === 'string' ? orgLinkError : 'Could not complete organisation link.'}</span>
                  </div>
                )}

                <div>
                  <label className="block text-xs font-semibold text-slate-700 mb-1">Organisation</label>
                  <select
                    value={selectedOrganisationId}
                    onChange={(e) => setSelectedOrganisationId(e.target.value)}
                    className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs"
                  >
                    <option value="">Choose organisation</option>
                    {organisations.map(org => (
                      <option key={org.id} value={org.id}>{org.name}</option>
                    ))}
                  </select>
                  {client.organisation_id && (
                    <p className="text-[10px] text-slate-500 mt-1">
                      Current organisation: {client.organisation_name || client.organisation_id}
                    </p>
                  )}
                </div>

                <label className="flex items-start gap-2 p-3 rounded-xl bg-emerald-50 border border-emerald-100">
                  <input
                    type="checkbox"
                    checked={addToRoster}
                    onChange={(e) => setAddToRoster(e.target.checked)}
                    className="mt-0.5"
                  />
                  <span>
                    <span className="block text-xs font-bold text-emerald-900">Add / match client on employee roster</span>
                    <span className="block text-[10px] text-emerald-800 mt-0.5">
                      Uses the client email as the roster key and activates the corporate entitlement going forward.
                    </span>
                  </span>
                </label>

                <div className="rounded-xl border border-indigo-100 bg-indigo-50/40 p-4">
                  <div className="flex items-start justify-between gap-3">
                    <div>
                      <h4 className="text-xs font-bold text-slate-900">Add sessions from before the portal</h4>
                      <p className="text-[10px] text-slate-500 mt-0.5">
                        Add as many historical sessions as needed. Historical imports may include two or more sessions in the same week. Each one is saved as completed on its original date and included in billing for that month.
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={addHistoricalSessionRow}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-700 text-white text-[10px] font-bold"
                    >
                      <Plus className="w-3 h-3" />
                      Add Session
                    </button>
                  </div>

                  <div className="mt-3 space-y-3">
                    {historicalSessionRows.map((row, index) => (
                      <div key={index} className="p-3 rounded-xl bg-white border border-indigo-100">
                        <div className="flex items-center justify-between mb-2">
                          <span className="text-[10px] font-bold text-indigo-700">Historical Session {index + 1}</span>
                          <button
                            type="button"
                            onClick={() => removeHistoricalSessionRow(index)}
                            className="p-1 rounded text-rose-500 hover:bg-rose-50"
                            title="Remove historical session"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                          <div className="sm:col-span-1">
                            <label className="block text-[10px] font-semibold text-slate-600 mb-1">Date & time (CAT)</label>
                            <input
                              type="datetime-local"
                              value={row.starts_at}
                              max={catDateTimeInput()}
                              onChange={(e) => updateHistoricalSessionRow(index, 'starts_at', e.target.value)}
                              className="w-full px-2.5 py-2 border border-slate-200 rounded-lg text-xs"
                            />
                          </div>
                          <div>
                            <label className="block text-[10px] font-semibold text-slate-600 mb-1">Session type</label>
                            <select
                              value={row.session_type}
                              onChange={(e) => updateHistoricalSessionRow(index, 'session_type', e.target.value)}
                              className="w-full px-2.5 py-2 border border-slate-200 rounded-lg text-xs"
                            >
                              <option value="individual">Individual</option>
                              <option value="couple">Couple</option>
                              <option value="family">Family</option>
                            </select>
                          </div>
                          <div>
                            <label className="block text-[10px] font-semibold text-slate-600 mb-1">Mode</label>
                            <select
                              value={row.session_mode}
                              onChange={(e) => updateHistoricalSessionRow(index, 'session_mode', e.target.value)}
                              className="w-full px-2.5 py-2 border border-slate-200 rounded-lg text-xs"
                            >
                              <option value="in_person">In-Person</option>
                              <option value="virtual">Virtual</option>
                            </select>
                          </div>
                        </div>
                        <input
                          value={row.notes}
                          onChange={(e) => updateHistoricalSessionRow(index, 'notes', e.target.value)}
                          placeholder="Optional note"
                          className="mt-2 w-full px-2.5 py-2 border border-slate-200 rounded-lg text-xs"
                        />
                      </div>
                    ))}
                  </div>
                </div>

                <div>
                  <div className="flex items-center justify-between gap-3">
                    <div>
                      <h4 className="text-xs font-bold text-slate-900">Previous booking dates already in the portal</h4>
                      <p className="text-[10px] text-slate-500 mt-0.5">
                        Only checked sessions will be attributed to this organisation historically. Original dates and statuses are preserved.
                      </p>
                    </div>
                    <span className="text-[10px] font-bold text-indigo-700 bg-indigo-50 px-2 py-1 rounded-lg">
                      {selectedHistoricalBookingIds.length} selected
                    </span>
                  </div>

                  <div className="mt-3 border border-slate-200 rounded-xl divide-y divide-slate-100 overflow-hidden">
                    {bookings.filter(b => new Date(b.starts_at).getTime() <= Date.now()).length === 0 ? (
                      <div className="p-5 text-center text-xs text-slate-400">No previous bookings are available for historical attribution.</div>
                    ) : (
                      bookings
                        .filter(b => new Date(b.starts_at).getTime() <= Date.now())
                        .sort((a, b) => new Date(b.starts_at) - new Date(a.starts_at))
                        .map((booking) => {
                          const dt = formatSessionDateTime(booking.starts_at);
                          const alreadyOtherOrg = booking.organisation_id && booking.organisation_id !== selectedOrganisationId;
                          const selected = selectedHistoricalBookingIds.includes(booking.id);
                          return (
                            <label
                              key={booking.id}
                              className={`flex items-start gap-3 p-3 ${alreadyOtherOrg ? 'opacity-50 bg-slate-50' : 'hover:bg-slate-50 cursor-pointer'}`}
                            >
                              <input
                                type="checkbox"
                                checked={selected}
                                disabled={alreadyOtherOrg}
                                onChange={() => toggleHistoricalBooking(booking.id)}
                                className="mt-1"
                              />
                              <div className="flex-1 min-w-0">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="text-xs font-bold text-slate-900">{dt.full}</span>
                                  <span className="text-[10px] capitalize text-slate-500">{booking.session_type} · {booking.session_mode === 'virtual' ? 'Virtual' : 'In-Person'}</span>
                                  <span className="text-[10px] font-semibold text-slate-500">{booking.status}</span>
                                </div>
                                {booking.organisation_name && (
                                  <p className="text-[10px] text-indigo-700 mt-1">
                                    Already attributed to {booking.organisation_name}
                                  </p>
                                )}
                              </div>
                            </label>
                          );
                        })
                    )}
                  </div>
                </div>

                <div className="p-3 rounded-xl bg-amber-50 border border-amber-100 text-[10px] text-amber-800">
                  Historical dates remain in their original month. They will not consume the client&apos;s current-month allocation.
                </div>
              </div>

              <div className="p-4 border-t border-slate-100 flex justify-end gap-2 bg-white">
                <button
                  type="button"
                  onClick={() => setOrgLinkModalOpen(false)}
                  className="px-4 py-2 border border-slate-200 text-slate-600 text-xs font-semibold rounded-lg hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={
                    orgLinkBusy ||
                    !selectedOrganisationId ||
                    (selectedHistoricalBookingIds.length === 0 && !historicalSessionRows.some(row => row.starts_at))
                  }
                  className="px-4 py-2 bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-semibold rounded-lg shadow disabled:opacity-50"
                >
                  {orgLinkBusy ? 'Saving...' : 'Save Organisation & Historical Sessions'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Quick Booking Modal */}
      {bookModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/70 backdrop-blur-sm">
          <div className="bg-white w-full max-w-lg rounded-2xl shadow-2xl border border-slate-200 overflow-hidden">
            <div className="p-5 border-b border-slate-100 flex items-center justify-between">
              <h3 className="font-bold text-slate-900 text-base">Schedule Appointment for {client.first_name}</h3>
              <button onClick={() => setBookModalOpen(false)} className="p-1 text-slate-400 hover:text-slate-600 rounded">
                <X className="w-5 h-5" />
              </button>
            </div>
            {bookError && (
              <div className="mx-5 mt-4 p-3 bg-rose-50 border border-rose-200 rounded-xl text-rose-700 text-xs flex items-center gap-2">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{bookError}</span>
              </div>
            )}
            <form onSubmit={handleCreateBooking} className="p-5 space-y-4">
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs font-semibold text-slate-700 mb-1">Session Type</label>
                  <select
                    value={bookForm.session_type}
                    onChange={(e) => setBookForm({ ...bookForm, session_type: e.target.value })}
                    className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs"
                  >
                    <option value="individual">Individual (Blue)</option>
                    <option value="couple">Couple (Purple)</option>
                    <option value="family">Family (Green)</option>
                  </select>
                </div>
                <div>
                  <label className="block text-xs font-semibold text-slate-700 mb-1">Session Mode</label>
                  <select
                    value={bookForm.session_mode}
                    onChange={(e) => setBookForm({ ...bookForm, session_mode: e.target.value })}
                    className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs"
                  >
                    <option value="in_person">In-Person (Clinic)</option>
                    <option value="virtual">Virtual (Video)</option>
                  </select>
                </div>
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 mb-1">Assigned Therapist</label>
                <select
                  value={bookForm.therapist_id}
                  onChange={(e) => setBookForm({ ...bookForm, therapist_id: e.target.value })}
                  className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs"
                >
                  {therapists.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name} {t.supports_in_person ? '(In-Person' : ''}{t.supports_virtual ? ' & Virtual)' : ')'}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 mb-1">Start Date & Time (CAT)</label>
                <input
                  type="datetime-local"
                  required
                  value={bookForm.starts_at}
                  onChange={(e) => setBookForm({ ...bookForm, starts_at: e.target.value })}
                  className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs focus:ring-2 focus:ring-emerald-500"
                />
              </div>

              <div>
                <label className="block text-xs font-semibold text-slate-700 mb-1">Session Notes (Optional)</label>
                <input
                  type="text"
                  value={bookForm.notes}
                  onChange={(e) => setBookForm({ ...bookForm, notes: e.target.value })}
                  placeholder="e.g. Initial intake review consultation"
                  className="w-full px-3 py-2 border border-slate-200 rounded-lg text-xs"
                />
              </div>

              <div className="pt-3 border-t border-slate-100 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setBookModalOpen(false)}
                  className="px-4 py-2 border border-slate-200 text-slate-600 text-xs font-semibold rounded-lg hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={bookLoading}
                  className="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold rounded-lg shadow disabled:opacity-50"
                >
                  {bookLoading ? 'Scheduling...' : 'Confirm Appointment'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Read-Only Intake Submission Modal */}
      {intakeModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/70 backdrop-blur-sm">
          <div className="bg-white w-full max-w-3xl max-h-[90vh] rounded-2xl shadow-2xl border border-slate-200 flex flex-col overflow-hidden animate-fadeIn">
            {/* Modal Header */}
            <div className="p-5 border-b border-slate-100 flex items-center justify-between bg-slate-50/70">
              <div className="flex items-center gap-3">
                <div className="w-10 h-10 rounded-xl bg-emerald-100 text-emerald-700 flex items-center justify-center font-bold">
                  <FileText className="w-5 h-5" />
                </div>
                <div>
                  <h3 className="font-black text-slate-900 text-base">
                    Client Intake Form Record
                  </h3>
                  <p className="text-xs text-slate-500">
                    {selectedIntake?.submitted_at
                      ? `Submitted: ${formatSessionDateTime(selectedIntake.submitted_at).full}`
                      : 'Historical Client Record'}
                  </p>
                </div>
              </div>
              <div className="flex items-center gap-3">
                {selectedIntake?.is_high_risk ? (
                  <span className="px-3 py-1 rounded-full text-xs font-black bg-rose-100 text-rose-800 border border-rose-300 flex items-center gap-1.5">
                    <AlertCircle className="w-3.5 h-3.5" /> High Risk
                  </span>
                ) : (
                  <span className="px-3 py-1 rounded-full text-xs font-bold bg-emerald-100 text-emerald-800 border border-emerald-300 flex items-center gap-1.5">
                    <ShieldCheck className="w-3.5 h-3.5" /> Standard Triage
                  </span>
                )}
                <button
                  onClick={() => {
                    setIntakeModalOpen(false);
                    setSelectedIntake(null);
                  }}
                  className="p-1.5 text-slate-400 hover:text-slate-600 rounded-lg hover:bg-slate-200/60 transition"
                >
                  <X className="w-5 h-5" />
                </button>
              </div>
            </div>

            {/* Modal Content (Scrollable) */}
            <div className="p-6 overflow-y-auto space-y-6 text-slate-800 text-xs">
              {intakeLoading ? (
                <div className="py-12 flex flex-col items-center justify-center gap-2">
                  <div className="w-8 h-8 border-4 border-emerald-600 border-t-transparent rounded-full animate-spin"></div>
                  <p className="text-slate-400">Loading intake record...</p>
                </div>
              ) : selectedIntake ? (
                (() => {
                  const sub = selectedIntake.submission_data || {};
                  const safety = sub.safety_screen || {};
                  return (
                    <div className="space-y-6">
                      {/* Notice Banner */}
                      <div className="p-3 bg-amber-50 border border-amber-200/80 rounded-xl text-amber-800 text-xs flex items-center gap-2">
                        <ShieldCheck className="w-4 h-4 shrink-0 text-amber-600" />
                        <span>This is an official immutable client intake submission. All viewing access is logged for clinical compliance.</span>
                      </div>

                      {/* Section 1: Client Information */}
                      <div className="space-y-2">
                        <h4 className="font-bold text-slate-900 text-xs uppercase tracking-wider text-emerald-700 flex items-center gap-1.5 pb-1 border-b border-slate-100">
                          <User className="w-3.5 h-3.5" /> Client Identification & Demographics
                        </h4>
                        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 p-3 bg-slate-50 rounded-xl">
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Full Name</span>
                            <span className="font-bold text-slate-900">{sub.full_name || `${client.first_name} ${client.last_name}`}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Date of Birth / Age</span>
                            <span className="font-semibold text-slate-800">{sub.dob || client.date_of_birth || 'N/A'} {sub.age ? `(${sub.age} yrs)` : ''}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Gender</span>
                            <span className="font-semibold text-slate-800">{sub.gender || 'Not specified'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Phone Number</span>
                            <span className="font-semibold text-slate-800">{sub.phone || client.phone || 'N/A'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Email Address</span>
                            <span className="font-semibold text-slate-800">{sub.email || client.email || 'N/A'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Preferred Contact / Location</span>
                            <span className="font-semibold text-slate-800">{sub.contact_method || 'Phone'} • {sub.location || client.location || 'N/A'}</span>
                          </div>
                        </div>
                      </div>

                      {/* Section 2: Emergency Contact */}
                      <div className="space-y-2">
                        <h4 className="font-bold text-slate-900 text-xs uppercase tracking-wider text-emerald-700 flex items-center gap-1.5 pb-1 border-b border-slate-100">
                          <Phone className="w-3.5 h-3.5" /> Emergency Contact
                        </h4>
                        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 p-3 bg-slate-50 rounded-xl">
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Contact Person</span>
                            <span className="font-bold text-slate-900">{sub.emergency_contact_name || sub.emergency_name || 'None provided'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Relationship</span>
                            <span className="font-semibold text-slate-800">{sub.emergency_contact_relationship || sub.emergency_relationship || 'N/A'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Emergency Phone</span>
                            <span className="font-semibold text-slate-800">{sub.emergency_contact_phone || sub.emergency_phone || 'N/A'}</span>
                          </div>
                        </div>
                      </div>

                      {/* Section 3: Reason for Seeking Support & Areas */}
                      <div className="space-y-2">
                        <h4 className="font-bold text-slate-900 text-xs uppercase tracking-wider text-emerald-700 flex items-center gap-1.5 pb-1 border-b border-slate-100">
                          <FileText className="w-3.5 h-3.5" /> Reason for Seeking Support
                        </h4>
                        <div className="p-4 bg-slate-50 rounded-xl space-y-3">
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold mb-1">Primary Reason / Background</span>
                            <p className="text-slate-800 whitespace-pre-wrap leading-relaxed font-medium">
                              {sub.reason_for_seeking_therapy || sub.reason || 'None provided'}
                            </p>
                          </div>
                          {Array.isArray(sub.support) && sub.support.length > 0 && (
                            <div>
                              <span className="text-[10px] text-slate-400 block font-semibold mb-1.5">Areas of Support Requested</span>
                              <div className="flex flex-wrap gap-1.5">
                                {sub.support.map((item, i) => (
                                  <span key={i} className="px-2.5 py-0.5 rounded-md bg-emerald-100 text-emerald-800 text-[11px] font-semibold">
                                    {item}
                                  </span>
                                ))}
                                {sub.support_other && (
                                  <span className="px-2.5 py-0.5 rounded-md bg-teal-100 text-teal-800 text-[11px] font-semibold">
                                    Other: {sub.support_other}
                                  </span>
                                )}
                              </div>
                            </div>
                          )}
                        </div>
                      </div>

                      {/* Section 4: Safety & Wellbeing Screening */}
                      <div className="space-y-2">
                        <h4 className="font-bold text-slate-900 text-xs uppercase tracking-wider text-rose-700 flex items-center gap-1.5 pb-1 border-b border-slate-100">
                          <AlertCircle className="w-3.5 h-3.5" /> Safety & Wellbeing Screening
                        </h4>
                        <div className="p-4 bg-slate-50 rounded-xl space-y-3">
                          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                            <div className="p-2.5 bg-white rounded-lg border border-slate-200">
                              <span className="text-[10px] text-slate-400 block font-semibold">Self-Harm Thoughts</span>
                              <span className={`text-xs font-bold ${
                                sub.self_harm === 'Yes' || safety.self_harm === 'Yes' ? 'text-rose-600' : 'text-slate-800'
                              }`}>
                                {safety.self_harm || sub.self_harm || 'No'}
                              </span>
                            </div>
                            <div className="p-2.5 bg-white rounded-lg border border-slate-200">
                              <span className="text-[10px] text-slate-400 block font-semibold">Harm to Others</span>
                              <span className={`text-xs font-bold ${
                                sub.harm_others === 'Yes' || safety.harm_others === 'Yes' ? 'text-rose-600' : 'text-slate-800'
                              }`}>
                                {safety.harm_others || sub.harm_others || 'No'}
                              </span>
                            </div>
                            <div className="p-2.5 bg-white rounded-lg border border-slate-200">
                              <span className="text-[10px] text-slate-400 block font-semibold">Unsafe Environment</span>
                              <span className={`text-xs font-bold ${
                                sub.unsafe === 'Yes' || safety.unsafe_environment === 'Yes' ? 'text-rose-600' : 'text-slate-800'
                              }`}>
                                {safety.unsafe_environment || sub.unsafe || 'No'}
                              </span>
                            </div>
                            <div className="p-2.5 bg-white rounded-lg border border-slate-200">
                              <span className="text-[10px] text-slate-400 block font-semibold">Abuse / Violence</span>
                              <span className={`text-xs font-bold ${
                                sub.abuse === 'Yes' || safety.abuse_experienced === 'Yes' ? 'text-rose-600' : 'text-slate-800'
                              }`}>
                                {safety.abuse_experienced || sub.abuse || 'No'}
                              </span>
                            </div>
                          </div>

                          {(sub.risk_details || safety.risk_details) && (
                            <div className="p-3 bg-rose-50 border border-rose-200 rounded-lg text-rose-900">
                              <span className="text-[10px] font-bold uppercase tracking-wider block text-rose-700">Risk Details & Immediate Context</span>
                              <p className="mt-1">{sub.risk_details || safety.risk_details}</p>
                            </div>
                          )}

                          {Array.isArray(sub.wellbeing_symptoms) && sub.wellbeing_symptoms.length > 0 && (
                            <div>
                              <span className="text-[10px] text-slate-400 block font-semibold mb-1.5">Reported Wellbeing Symptoms</span>
                              <div className="flex flex-wrap gap-1.5">
                                {sub.wellbeing_symptoms.map((sym, i) => (
                                  <span key={i} className="px-2 py-0.5 rounded bg-slate-200/80 text-slate-800 text-[11px]">
                                    {sym}
                                  </span>
                                ))}
                              </div>
                            </div>
                          )}
                        </div>
                      </div>

                      {/* Section 5: Prior Support & Declarations */}
                      <div className="space-y-2">
                        <h4 className="font-bold text-slate-900 text-xs uppercase tracking-wider text-emerald-700 flex items-center gap-1.5 pb-1 border-b border-slate-100">
                          <Check className="w-3.5 h-3.5" /> Clinical History & Consent
                        </h4>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 p-3 bg-slate-50 rounded-xl">
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Previous Mental Health Support</span>
                            <span className="font-semibold text-slate-800">
                              {sub.previous_support_choice || 'No'} {sub.previous_support_details ? `— ${sub.previous_support_details}` : ''}
                            </span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Current Medication</span>
                            <span className="font-semibold text-slate-800">{sub.medication || 'No'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Consent Signatory</span>
                            <span className="font-bold text-slate-900">{sub.consent_name || sub.signature || sub.full_name || 'Signed electronically'}</span>
                          </div>
                          <div>
                            <span className="text-[10px] text-slate-400 block font-semibold">Consent Date</span>
                            <span className="font-semibold text-slate-800">{sub.consent_date || 'On submission'}</span>
                          </div>
                        </div>
                      </div>
                    </div>
                  );
                })()
              ) : (
                <p className="text-slate-400 text-center py-6">No intake record details found.</p>
              )}
            </div>

            {/* Modal Footer */}
            <div className="p-4 border-t border-slate-100 bg-slate-50 flex items-center justify-between">
              <span className="text-[11px] text-slate-400">
                Foundations Counselling & Advisory CRM • Confidential Clinical Record
              </span>
              <button
                type="button"
                onClick={() => {
                  setIntakeModalOpen(false);
                  setSelectedIntake(null);
                }}
                className="px-4 py-2 bg-slate-800 hover:bg-slate-900 text-white text-xs font-semibold rounded-lg shadow transition"
              >
                Close Record
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

export default AdminClientDetail;
