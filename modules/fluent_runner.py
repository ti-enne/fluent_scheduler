import regex as re
from pathlib import Path
import ansys.fluent.core as pyfluent
from ansys.fluent.core.session_solver import Solver
import subprocess
import send2trash as s2t
import datetime
import logging
import textwrap
from numpy import ceil
import json

from .commission_parameters import CommissionParameters, CaseParameters, SubcaseParameters
from .fluent_flags import FluentTimeDiscretization,FluentSpatialSchemes, FluentTransientDurationMethod, FluentTransientType, FluentPseudoTimeStepMethod
from .transcript_elaborator import TranscriptElaboratorRuntime
from .commission_class import FluentRun

logger = logging.getLogger(__name__)
fluent_killer_path: Path =  Path(r"F:\01_FLUENT_SIM\UTILITIES_FLUENT\fluent_killer.bat")

class FluentSolver:
    def __init__(self, solver_instance : Solver, case: CaseParameters, cores:int=4):
        self.solver = solver_instance
        self.case = case
        self.cores = cores
    
    @classmethod
    def start_fluent(cls, case:CaseParameters, cores:int, gpu:bool=False, use_cluster:bool=False, cwd:Path=Path("."), host_ip:str=None, host_file:Path=None) -> "FluentSolver":
        if use_cluster and any([i==None for i in [host_file, host_ip]]):
            msg = "You must specify host_ip and host_file if using cluster"
            logger.error(msg)
            raise ValueError(msg)
        
        fluent_args = {
            "processor_count" : cores,
            "gpu" : gpu,
            "ui_mode" : "gui",
            "cwd" : r"F:\01_FLUENT_SIM\fluent_logs",
            "start_transcript" : False,
            # "graphics_driver" : "none",
            # "server_info_file_name" : "server.txt"
        }

        # Starting the fluent session
        max_retry_attempts = 10
        retry_attempt = 0
        while retry_attempt < max_retry_attempts:
            logger.info("Starting Fluent...")
            try:
                if use_cluster:
                    #Il nodo master è il ws-e063-0024 al quale è associato l'ip 192.168.50.1. Il ws-e063-0100 ha l'ip 192.168.50.2
                    add_arg = fr"-host_ip={host_ip} -t{cores} -cnf={host_file.absolute()} -mpi=intel"
                    fluent_session = pyfluent.launch_fluent(additional_arguments=add_arg, **fluent_args)
                else:
                    fluent_session = pyfluent.launch_fluent(**fluent_args)
                break
            except Exception as e:
                msg = textwrap.dedent(f'''
                                    Fluent session not started, trying again... Retry number {retry_attempt}: Error\t{e}
                                    Error type:\t{type(e)}
                                    Error:\t{repr(e)}
                                    ''')
                logging.error(msg)
                subprocess.run(fluent_killer_path) #Kill ALL the Fluent processes
                retry_attempt = retry_attempt + 1
                if retry_attempt == max_retry_attempts:
                    msg = "Solver could not be started. Stopping the script."
                    logger.error(msg)
                    raise (msg)
        
        return cls(solver_instance=fluent_session, cores = cores, case=case)
    
    def quit_fluent(self):
        self.solver.exit()
        
    def load_cas(self) -> FluentTimeDiscretization:
        logger.info("="*80, extra={"plain":True})
        logger.info(f"Loading case {self.case.parent_commission.name} -> {self.case.name}")
        self.solver.settings.file.read(file_type="case", file_name=self.case.cas_file_path)
        self.solver.tui.solve.set.expert("n", "n", "n")
        self.solver.settings.file.batch_options.confirm_overwrite = False #Enable auto-confirm on solver prompt
        self.residuals = self.solver.settings.solution.monitor.residual
        self.solver.chdir(str(self.case.folder_path.absolute()))
        self.solver.settings.file.batch_options.hide_answer =True
        self.solver.settings.file.batch_options.confirm_overwrite=True

    def solve_subcase(self, subcase:SubcaseParameters):
        subcase_solver = FluentSubcaseSolver(fluent_solver=self, subcase_params=subcase)
        subcase_solver.solve_subcase()
        logger.info("-"*80, extra={"plain":True})
        return subcase_solver
    
    def solve_all_subcases(self):
        self.solver_time_discretization = self.load_cas()
        for subcase in self.case.subcases_to_simulate:
            self.solve_subcase(subcase=subcase)
        self.quit_fluent()

class FluentSubcaseSolver:
    def __init__(self, fluent_solver:FluentSolver, subcase_params:SubcaseParameters) -> None:
        self.fluent_solver = fluent_solver
        self.solver = fluent_solver.solver
        # self.fluent_cwd = Path(self.solver.scheme.eval("(pwd)"))
        # print(self.fluent_cwd)
        self.subcase_params = subcase_params
        self.case_params = self.subcase_params.parent_case
        self.commission_params = self.subcase_params.parent_commission
    
    def solve_subcase(self):
        if not self.case_params.subcases_to_simulate:
            msg = f"No simulations to run for subcase {self.subcase_params.name}"
            logger.info(msg)
            return

        self.info_dict = {}
        self.residuals = self.solver.settings.solution.monitor.residual
        logger.info(f"Setting up {self.subcase_params._commissioncasesubcase_name}.")
        self.time_discretization = self._build_time_discretization()
        self.spatial_discretization = self._build_spatial_discretization()
        self.fluent_run = FluentRun.generate_new_run(self.subcase_params)
        self.transcript = TranscriptElaboratorRuntime(solver=self.solver, time_discretization=self.time_discretization, fluent_run=self.fluent_run, subcase_params=self.subcase_params, max_film_time=5, max_transient_time=5)
        self._start_transcript()
        self.transcript.print_to_fluent_console(f"Generated run folder {self.fluent_run.name}")
        self.info_dict.update({
            "subcase" : self.subcase_params._commissioncasesubcase_name,
            "time_discretization" : self.time_discretization.value,
            "run_number" : self.fluent_run.index
        })
        self._initialize_subcase()
        self.start_time = datetime.datetime.now() # Start time of the simulation
        self.date_formatting = "%d/%m/%Y %H:%M"
        self.transcript.define_image_callbacks()
        self._manage_named_expressions()
        self._manage_report_files()
        self._manage_solution_verbosity()
        self._manage_auto_save()
        self._manage_UDS_equations()
        self._define_transcript_callback()
        self._manage_residuals()
        self.solver.settings.file.write(file_type="case", file_name=self.case_params.cas_file_path) #To avoid auto-save writing .cas file.
        self._solve_first_order()
        self._solve_second_order()
        self._solve_UDS_equations()
        self.solver.settings.parallel.timer.usage()
        self.solver.settings.file.stop_transcript()
        # self._write_fluent_settings()
        self.end_time = datetime.datetime.now()       
        self.simulation_time = self.end_time - self.start_time
        self.solver.settings.file.write(file_type="case", file_name=self.case_params.cas_file_path)
        logger.info(f"End of simulation:\nStarted at: {self.start_time.strftime(self.date_formatting)}\nFinished at: {self.end_time.strftime(self.date_formatting)}\nSimulation duration: {self.simulation_time}")
        self._post_simulation_subcase()
        self._export_to_cfd_post()

    def _manage_convergence_conditions(self, active:bool=True)->None:
        equations = self.solver.settings.solution.controls.equations
        if all(item==False for item in equations().values()):
            active = False
        self.transcript.print_to_fluent_console(f"Setting convergence conditions to active={active}")
        convergence_conditions = self.solver.settings.solution.monitor.convergence_conditions.convergence_reports
        if len(convergence_conditions())==0:
            return
        for convergence_condition in convergence_conditions():
            convergence_conditions[convergence_condition] = {
                "active" : active,
                "print" : active
            }

    def _build_time_discretization(self):
        fluent_solver_mode = self.solver.settings.setup.general.solver.time() #Time discretization type
        return FluentTimeDiscretization(fluent_solver_mode)
    
    def _build_spatial_discretization(self) -> FluentSpatialSchemes:
        if self.subcase_params.first_order_solve:
            spatial_discretization = FluentSpatialSchemes.FIRST_ORDER_UW
        else:
            spatial_discretization = FluentSpatialSchemes.SECOND_ORDER_UW
        return spatial_discretization

    def _initialize_subcase(self):
        #Inizializzo o carico il file .dat del subcase
        if self.subcase_params.initialize:
            self.solver.settings.solution.initialization.initialization_type = "standard"
            self.solver.settings.solution.initialization.initialize() #Doppia inizializzazione perchè in caso di UDF nel materiale devo prima inizializzare per computare i defaults.
            self.solver.tui.solve.initialize.compute_defaults.all_zones()
            self.solver.settings.solution.initialization.initialize()
        else:
            self.solver.settings.file.read(file_type="data", file_name=self.subcase_params.dat_path.absolute())

    def _write_fluent_settings(self):
        save_path = self.fluent_run.path / f"{self.subcase_params.casesubcase_name}.flsettings"
        self.solver.tui.file.write_settings(str(save_path.absolute()))
    
    def _manage_named_expressions(self):
        equations_dict = self.subcase_params.equations_dict
        if equations_dict==None or len(equations_dict)==0:
            return
        for equation_name, equation_definition in equations_dict.items():
            named_expr = self.solver.settings.setup.named_expressions[equation_name]
            named_expr.definition = equation_definition
            self.transcript.print_to_fluent_console(f"Modified named expression {equation_name}\nDefinition: {equation_definition}.\nValue from expression evaluation: {named_expr.get_value()}")
        self.info_dict["named_expressions"] = equations_dict
        
    def _manage_report_files(self):
        if self.subcase_params.post_process == False:
            return
        #Gestione dei report files
        report_files = self.solver.settings.solution.monitor.report_files
        for rp_file_name in report_files().keys():
            report_file_path = self.fluent_run.path / f"{self.subcase_params.casesubcase_name}_{rp_file_name}-rfile.out"
            try:
                s2t.send2trash(report_file_path)
            except:
                pass
            report_files[rp_file_name]={
                "file_name" : report_file_path,
                "active" : True
            }
            self.transcript.print_to_fluent_console(f"Modified report file {rp_file_name} path: {repr(report_file_path)}")
    
    def _manage_solution_verbosity(self):
        #attivo il verbosity se sto utilizzando lo pseudo_time self.solver
        try:
            self.solver.settings.solution.run_calculation.pseudo_time_settings.verbosity = 1
        except:
            self.transcript.print_to_fluent_console("Verbosity not active. No info on time-step will be provided")
                
    def _manage_auto_save(self):
        auto_save_dict = {
            'root_name': f'./{self.subcase_params.casesubcase_name}',
            "case_frequency" : "if-mesh-is-modified",
            "retain_most_recent_files" : True,
        }
        if self.time_discretization == FluentTimeDiscretization.STEADY:
            every_n_iter = ceil(max([self.subcase_params.first_order_iterations, self.subcase_params.second_order_iterations])/3)
            if every_n_iter < 100:
                every_n_iter = 100
            elif every_n_iter > 5000:
                every_n_iter = 5000
            #attivo l'autosave visto che Fluent ha la tendenza di crashare.
            steady_autosave_dict = {
                "data_frequency" : every_n_iter, #ogni quante iter/Time step salvare
                'max_files': 1 # numero max di file recenti
            }
            auto_save_dict = auto_save_dict | steady_autosave_dict
            self.transcript.print_to_fluent_console(f"Autosaving data file every {every_n_iter}")
        
        self.solver.settings.file.auto_save = auto_save_dict
    
    def _manage_UDS_equations(self, active:bool=False):
        #Gestisco le equazioni delle UDS in modo che vengano risolte a posteriori.
        equations = self.solver.settings.solution.controls.equations
        if not hasattr(self, "_uds_equations"):
            self._uds_equations = [item for item in equations().keys() if re.search(r"uds", item)]
            if len(self._uds_equations)==0:
                self.transcript.print_to_fluent_console(f"No UDS to solve or manage.")
        if not self._uds_equations:
            return []
        for eq in equations:
            if eq in self._uds_equations:
                equations[eq] = active
            else:
                equations[eq] = not active
    
    def _start_transcript(self):
        # Gestisco il file transcript prodotto
        transcript_file_path = self.fluent_run.path / f"{self.subcase_params.casesubcase_name}_log.txt"
        try:
            if transcript_file_path.exists(): 
                transcript_file_path.unlink() #Elimino il file nel caso esista, sennò errore.
        except:
            logger.info(f"{transcript_file_path.name} do not exists.")
        self.solver.settings.file.start_transcript(file_name=transcript_file_path.absolute()) #Inizio a scrivere il file di transcript.
        
    def _define_transcript_callback(self) -> str:   
        self.transcript.print_to_fluent_console(f'Defining callback for transcript message event')
        def on_transcript_message(msg:str):
            self.transcript.elaborate_msg(msg=msg)
                        
        cbid = self.solver.transcript.register_callback(on_transcript_message)
        self.solver.transcript.start(write_to_stdout=True)
        return cbid
            
    def _manage_residuals(self):
        residuals = self.solver.settings.solution.monitor.residual
        residuals.options.residual_values.compute_local_scale = True
        
        if self.time_discretization != FluentTimeDiscretization.STEADY:
            residuals.options.criterion_type = "relative or absolute" # Only exists if the simulation is transient
            #Equation name [abs residuals, rel residuals]
            residuals_criteria={
                "continuity": [1e-1,1e-1], 
                ".*-velocity": [1e-3,1e-2], 
                "k": [1e-3,1e-2],
                "omega": [1e-3,1e-2],
                "epsilon": [1e-3,1e-2],
                "energy": [1e-4,1e-3],
                "vf-.*": [1e-3,1e-2] #multiphase residual
            }
        else: #steady-state
            if self.spatial_discretization == FluentSpatialSchemes.FIRST_ORDER_UW:
                residuals_criteria={
                    "continuity": [1e-4,1e-3], 
                    ".*-velocity": [1e-5,1e-4], 
                    "k": [1e-5,1e-4],
                    "omega": [1e-5,1e-4],
                    "epsilon": [1e-5,1e-4],
                    "energy": [1e-7,1e-6],
                    "vf-.*": [1e-3,1e-2] 
                }
            else:
                residuals_criteria={
                    "continuity": [1e-4,1e-2], 
                    ".*-velocity": [1e-5,1e-3], 
                    "k": [1e-5,1e-3],
                    "omega": [1e-5,1e-3],
                    "epsilon": [1e-5,1e-3],
                    "energy": [1e-7,1e-5],
                    "vf-.*": [1e-3,1e-2] 
                }
            
        for item in residuals.equations():
            for key,value in residuals_criteria.items():
                if re.match(key, item):
                    residuals.equations[item] = {
                        "absolute_criteria" : value[0],
                        "relative_criteria" : value[1],
                    }
        
        self.info_dict["residuals"] = {key:{key2:value2 for key2,value2 in value.items() if "criteria" in key2} for key,value in residuals.equations().items()}
        self.transcript.print_to_fluent_console("Modifying residuals convergence criteria.")
        return

    def _setup_steady_controls(self, iter:int):
        if self.time_discretization != FluentTimeDiscretization.STEADY:
            return
        
        pseudo_time_settings = self.solver.settings.solution.run_calculation.pseudo_time_settings
        time_step_method = pseudo_time_settings.time_step_method.time_step_method()
        time_step_method = FluentPseudoTimeStepMethod(time_step_method)
        if time_step_method == FluentPseudoTimeStepMethod.AUTOMATIC:
            time_scale_factor = pseudo_time_settings.time_step_method.time_step_size_scale_factor
            if time_scale_factor() != self.subcase_params.time_step_size:
                self.transcript.print_to_fluent_console(f"Setting time-step scale factor to {self.subcase_params.time_step_size}")
                time_scale_factor.set_state(self.subcase_params.time_step_size)
                self.info_dict["time_step_scale_factor"] = self.subcase_params.time_step_size
        elif time_step_method == FluentPseudoTimeStepMethod.USER_SPECIFIED:
            pseudo_time_step_size = pseudo_time_settings.time_step_method.pseudo_time_step_size
            if pseudo_time_step_size() != self.subcase_params.time_step_size:
                self.transcript.print_to_fluent_console(f"Setting pseudo-time-step size to {self.subcase_params.time_step_size}")
                pseudo_time_step_size.set_state(self.subcase_params.time_step_size)
                self.info_dict["pseudo_time_step_size"] = self.subcase_params.time_step_size
        
        self.solver.settings.solution.run_calculation.iter_count = iter
        return
    
    def _setup_transient_controls(self, iterations:int) -> None:
        if self.time_discretization == FluentTimeDiscretization.STEADY:
            return
        
        transient_type = self.solver.settings.solution.run_calculation.transient_controls.type()
        transient_type = FluentTransientType(transient_type)
        transient_controls = self.solver.settings.solution.run_calculation.transient_controls
        self.info_dict["transient_type"] = transient_type.value
        if transient_type == FluentTransientType.FIXED:
            self.transcript.print_to_fluent_console(f'Solving for {iterations} time steps')
            transient_controls.time_step_size = self.subcase_params.time_step_size
            transient_controls.time_step_count = iterations
            self.info_dict.update({
                "time_step_size" : self.subcase_params.time_step_size,
                "time_step_count" : iterations
            })
            return
        
        duration_specification = self.solver.settings.solution.run_calculation.transient_controls.duration_specification_method()
        duration_specification = FluentTransientDurationMethod(duration_specification)
        
        if duration_specification == FluentTransientDurationMethod.TOTAL_TIME:
            self.transcript.print_to_fluent_console(f'Setting total time to: {iterations}s')
            transient_controls.total_time = iterations
            self.info_dict["total_time"] = iterations
        elif duration_specification == FluentTransientDurationMethod.TOTAL_TIME_STEPS:
            self.transcript.print_to_fluent_console(f'Setting total time steps: {iterations}s')
            transient_controls.total_time_step_count = iterations
            self.info_dict["total_time_step_count"] = iterations
        elif duration_specification == FluentTransientDurationMethod.INCREMENTAL_TIME:
            self.transcript.print_to_fluent_console(f'Solving for {iterations}s')
            transient_controls.incremental_time = iterations
            self.info_dict["incremental_time"] = iterations
        elif duration_specification == FluentTransientDurationMethod.INCREMENTAL_TIME_STEPS:
            self.transcript.print_to_fluent_console(f'Solving for {iterations} time steps')
            transient_controls.time_step_count = iterations
            self.info_dict["incremental_time_step"] = iterations
        else:
            logger.error("Duration specification type not found.")
        return
    
    def _solve_first_order(self) -> None:
        if not self.subcase_params.first_order_solve:
            return
        discretization_schemes = self.solver.settings.solution.methods.spatial_discretization.discretization_scheme
        self.spatial_discretization = FluentSpatialSchemes.FIRST_ORDER_UW.value
        discretization_schemes["mom"] = self.spatial_discretization
        self._manage_residuals()
        if self.time_discretization == FluentTimeDiscretization.STEADY:
            start_at = f"iter: {self.transcript.get_current_iteration_number()}"
            self._setup_steady_controls(iter=self.subcase_params.first_order_iterations)
            logger.info(f"Solving steady-state first-order simulation.\nStarted at: {self.start_time.strftime(self.date_formatting)}")
        else:
            start_at = f"time-step: {self.transcript.get_current_flow_time()}"
            self._manage_convergence_conditions(active=False)
            self._setup_transient_controls(self.subcase_params.first_order_iterations)                
            logger.info(f"Solving transient first-order simulation.\nStarted at: {self.start_time.strftime(self.date_formatting)}")
        try:
            self.solver.settings.solution.run_calculation.calculate()
        except RuntimeError:
            logger.info(f"Calculation {self.time_discretization.value} has been stopped.")
        logger.info(f"Finished {self.time_discretization.value} first-order simulation")
        dat_file_path = self.case_params.folder_path / f"{self.subcase_params.casesubcase_name}_1storder.dat.h5"
        self.solver.settings.file.write(file_type="data", file_name=dat_file_path.absolute()) #salvo il .dat
        end_at =  self.transcript.get_current_iteration_number()
        self.info_dict["spatial_discretization"] = self.spatial_discretization
        self.info_dict["first_order_solve"] = f"Started at {start_at} , ended at: {end_at}, converged: {self.solver.rp_vars("solution/converged?")}"
        
    def _solve_second_order(self):
        if not self.subcase_params.second_order_solve:
            return
        discretization_schemes = self.solver.settings.solution.methods.spatial_discretization.discretization_scheme
        self.spatial_discretization = FluentSpatialSchemes.SECOND_ORDER_UW.value
        discretization_schemes["mom"] = self.spatial_discretization
        self._manage_residuals()
        self._manage_convergence_conditions(active=False)
        
        # STEADY
        if self.time_discretization == FluentTimeDiscretization.STEADY:
            second_order_no_convcond_iter = 100
            start_at = f"iter: {self.transcript.get_current_iteration_number()}"
            if second_order_no_convcond_iter < self.subcase_params.second_order_iterations:
                logger.info(f"Solving steady-state second-order with convergence conditions disabled.\nStarted at: {self.start_time.strftime(self.date_formatting)}")
                self._manage_convergence_conditions(active=False)
                self._setup_steady_controls(iter=second_order_no_convcond_iter)
                try:
                    self.solver.settings.solution.run_calculation.calculate()
                except RuntimeError:
                    logger.info(f"Calculation {self.time_discretization.value} has been stopped.")
                logger.info(f"Solving steady-state second-order simulation.\nStarted at: {self.start_time.strftime(self.date_formatting)}")
                self._manage_convergence_conditions(active=True)
            self._setup_steady_controls(iter=self.subcase_params.second_order_iterations)
                        
        # TRANSIENT
        else:
            start_at = f"time-step: {self.transcript.get_current_flow_time()}"
            self._manage_convergence_conditions(active=False)
            self._setup_transient_controls(self.subcase_params.second_order_iterations)                
            logger.info(f"Solving transient second-order simulation.\nStarted at: {self.start_time.strftime(self.date_formatting)}")
        
        try:
            self.solver.settings.solution.run_calculation.calculate()
        except RuntimeError:
            logger.info(f"Calculation {self.time_discretization.value} has been stopped.")
        logger.info(f"Finished {self.time_discretization.value} second-order simulation")
        dat_file_path = self.case_params.folder_path / f"{self.subcase_params.casesubcase_name}.dat.h5"
        self.solver.settings.file.write(file_type="data", file_name=dat_file_path.absolute()) #salvo il .dat
        end_at =  self.transcript.get_current_iteration_number()
        self.info_dict["spatial_discretization"] = " and ".join((self.info_dict.get("spatial_discretization",""), self.spatial_discretization))
        self.info_dict["second_order_solve"] = f"Started at {start_at} , ended at: {end_at}, converged: {self.solver.rp_vars("solution/converged?")}"

    def _solve_UDS_equations(self, iter:int=100):
        if len(self._uds_equations)==0:
            return []
        self._manage_UDS_equations(active=True)
        self.transcript.print_to_fluent_console(f"Disabled main equations and enabled UDS. Solving UDS equations.")
        logger.info("Solving UDS equations")
        discretization_schemes = self.solver.settings.solution.methods.spatial_discretization.discretization_scheme
        uds_equation_names = [item for item in discretization_schemes() if item.startswith("uds")]
        for eq in uds_equation_names:
            discretization_schemes[eq] = FluentSpatialSchemes.SECOND_ORDER_UW.value
        # if iter > self.subcase_params.second_order_iterations:
        #     iter = self.subcase_params.second_order_iterations
        self.solver.settings.solution.run_calculation.iter_count = iter
        try:
            self.solver.settings.solution.run_calculation.calculate()
        except RuntimeError:
            logger.info(f"Calculation {self.time_discretization.value} has been stopped.")
        self._manage_UDS_equations(active=False)
        dat_file_path = self.case_params.folder_path / f"{self.subcase_params.casesubcase_name}.dat.h5"
        self.solver.settings.file.write(file_type="data", file_name=dat_file_path.absolute()) #salvo il .dat
        logger.info("Finished UDS simulation")
            
    def _post_simulation_subcase(self):
        logger.info("Initiating postprocessing...")
        #Creo il file che tiene traccia delle simulazioni effettuate nel caso non esista.
        analisi_folder_path = self.case_params.folder_path.parent
        log_file_path = analisi_folder_path / "simulation_log.txt"
        if not log_file_path.exists(): #creo il file se non esistente
            with open(log_file_path, "w") as f:
                pass
        
        all_simulations_log_file = Path(r"F:\01_FLUENT_SIM\UTILITIES_FLUENT\all_sim_log_file.txt")
        if not all_simulations_log_file.exists():
            with open(all_simulations_log_file, "w") as f:
                pass            
        
        self.transcript.export_to_csv()
        # self.fluent_run.elaborate_out_log_files()
        self.fluent_run.generate_plot_imgs()
        
        self.info_dict.update({
            "case_parameters" : self.case_params.to_dict(),
            "subcase_parameters" : self.subcase_params.to_dict(),
            # "parallel_time_usage" : self.transcript.parallel_time_usage,
        })
        info_dict_save_path = self.fluent_run.path / "simulation_info.json"
        with open(info_dict_save_path, "w") as f:
            json.dump(self.info_dict, f, indent=4)
        
        try:
            with open(log_file_path, "a") as f:
                f.write(f"{self.fluent_run.name}\t{self.end_time}\t{self.subcase_params.casesubcase_name}\tdurata simulazione: {self.simulation_time}\tnumero di core: {self.fluent_solver.cores}\n")
            
            with open(all_simulations_log_file, "a") as f:
                f.write(f"{self.end_time}\t{self.subcase_params._commissioncasesubcase_name}\tdurata simulazione: {self.simulation_time}\tnumero di core: {self.fluent_solver.cores}\n")
        except Exception as e:
            logger.error(f"Log file could not be written or the subcase was not simulated. Error {e}")
        logger.info("Postprocessing finished.")

    def _export_to_cfd_post(self):
        if not self.subcase_params.export_to_cfd_post:
            return
        qtys_list = self.case_params.data_file_quantities_list
        self.solver.tui.file.export.cdat_for_cfd_post__and__ensight(self.subcase_params.casesubcase_name, "()", "*", "()", " ".join(qtys_list), "()", "n")
        
